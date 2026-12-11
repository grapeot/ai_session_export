from __future__ import annotations

import sqlite3
import time
from datetime import date
from pathlib import Path
from typing import Any

from ..markdown import render_markdown
from ..models import MessageTurn, SessionRecord
from ..utils import (
    ArchiveClaimIndex,
    archived_session_id,
    atomic_write_archive,
    ms_to_date,
    resolve_output_path,
    session_aware_output_path,
    should_skip_session,
)


FAST_BOOTSTRAP_MS = 2 * 60 * 60 * 1000
FAST_OVERLAP_MS = 30 * 60 * 1000


def _session_activity_max(conn: sqlite3.Connection, session_id: str, *, include_updates: bool = False) -> int:
    """Max timestamp across a session's message and part rows."""

    stamp = "MAX(COALESCE(time_created, 0), COALESCE(time_updated, 0))" if include_updates else "COALESCE(time_created, 0)"
    row = conn.execute(
        f"""
        SELECT MAX(t) FROM (
            SELECT {stamp} AS t FROM message WHERE session_id = ?
            UNION ALL
            SELECT {stamp} FROM part WHERE session_id = ?
        )
        """,
        (session_id, session_id),
    ).fetchone()
    return int(row[0] or 0)


def _resolve_archive_path(
    output_dir: Path,
    entries: dict[str, Any],
    session_id: str,
    record: SessionRecord,
    *,
    dry_run: bool,
    archive_index: ArchiveClaimIndex,
) -> Path:
    """Pick the archive file to (re)write for a session.

    The per-session ``sessions[session_id].output_file`` mapping is the primary
    pointer; it is probed defensively so a replaced file falls through. In
    dry-run the mapping is used only when it already points at a live file —
    renames are skipped so nothing on disk changes.
    """
    entry = entries.get(session_id)
    previous = entry.get("output_file") if isinstance(entry, dict) else None
    if previous:
        mapped = output_dir / Path(previous).name
        if mapped.is_file() and archived_session_id(mapped) == session_id:
            if dry_run:
                return mapped
            return resolve_output_path(output_dir, previous, record.date, record.title)
    return session_aware_output_path(
        output_dir, session_id, record.date, record.title, archive_index=archive_index
    )


def load_opencode_session_messages(
    conn: sqlite3.Connection, session_id: str
) -> tuple[list[MessageTurn], list[str], int, int, bool]:
    """Load human-readable turns plus a transcript-growth watermark ceiling.

    Returns ``(turns, sorted_models, user_count, ceiling_ms, settled)``.
    ``settled=True`` means every row of this transcript rendered cleanly
    (assistant/tool rows carrying non-text parts — a tool call with no output
    text — are a normal final state) and the caller may advance the session's
    watermark up to its message+part activity maximum. ``settled=False``
    means a user row has no text yet, or a message row has no part rows at
    all, so text may still stream in at/after ``ceiling_ms`` and the
    watermark must stop below it.
    """
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id,
               COALESCE(json_extract(data, '$.role'), ''),
               COALESCE(json_extract(data, '$.model.modelID'), json_extract(data, '$.modelID'), ''),
               time_created
        FROM message
        WHERE session_id = ?
        ORDER BY time_created ASC
        """,
        (session_id,),
    )

    messages: list[MessageTurn] = []
    models: set[str] = set()
    user_count = 0
    cursor_ceiling = 0
    settled = True

    for message_id, role, model_id, time_created in cursor.fetchall():
        turn_time = int(time_created) if time_created is not None else 0
        cursor.execute(
            """
            SELECT COALESCE(json_extract(data, '$.type'), ''),
                   COALESCE(json_extract(data, '$.text'), '')
            FROM part
            WHERE session_id = ?
              AND message_id = ?
            ORDER BY time_created ASC
            """,
            (session_id, message_id),
        )
        part_rows = cursor.fetchall()
        content = "".join(text for kind, text in part_rows if kind == "text").strip()
        if not content:
            if role == "user" or not part_rows:
                # A user row without text, or a message row with no part rows
                # at all: text may still be streaming in at/after this
                # timestamp. Assistant/tool rows carrying non-text parts (a
                # tool call with no output text) are a final state and stay
                # settled.
                settled = False
                if cursor_ceiling >= turn_time:
                    cursor_ceiling = turn_time - 1
            continue
        if settled:
            cursor_ceiling = max(cursor_ceiling, turn_time)
        normalized_model = str(model_id).strip() or None
        messages.append(MessageTurn(role=role, content=content, time_created=turn_time, model=normalized_model))
        if role == "user":
            user_count += 1
        if normalized_model:
            models.add(normalized_model)

    return messages, sorted(models), user_count, int(cursor_ceiling), bool(settled)


def export_opencode(
    output_dir: Path,
    state: dict[str, Any],
    *,
    db_path: Path,
    full: bool,
    dry_run: bool,
    since_date: date | None,
    fast: bool = False,
) -> dict[str, Any]:
    if fast and (full or since_date is not None):
        raise ValueError("fast OpenCode export cannot be combined with full or since_date")
    if not db_path.exists():
        raise FileNotFoundError(f"OpenCode database not found: {db_path}")

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    opencode_state = state.setdefault("opencode", {})
    session_entries: dict[str, Any] = opencode_state.setdefault("sessions", {})
    # One-time migration of pre-watermark shapes. The original shape keyed
    # freshness on session creation time ("created since the last run"), which
    # froze sessions that kept growing after their first export; an interim
    # shape used a global message-time cutoff, which burned the cursor whenever
    # a different completed session pushed it past a retryable session's
    # unexported rows. Whichever legacy cursor is present becomes
    # default_watermark: the freshness floor for sessions without a per-session
    # entry, and the adopted watermark for existing entries. Legacy keys are
    # dropped so the migration happens exactly once; message timestamps are
    # always >= their session's creation time, so no full-history rescan and no
    # backwards move.
    legacy_cursor = None
    if "last_message_time" in opencode_state:
        legacy_cursor = int(opencode_state.pop("last_message_time"))
    elif "last_session_time" in opencode_state:
        legacy_cursor = int(opencode_state.pop("last_session_time"))
    if legacy_cursor is not None:
        opencode_state.setdefault("default_watermark", legacy_cursor)
        for entry in session_entries.values():
            if isinstance(entry, dict):
                entry.setdefault("watermark", legacy_cursor)
    default_watermark = int(opencode_state.get("default_watermark", 0))

    cursor = conn.cursor()
    query = "SELECT id, title, directory, time_created FROM session"
    order = " ORDER BY time_created ASC"
    retry_ids: set[str] = set()
    if fast:
        started = time.time_ns() // 1_000_000
        previous = int(opencode_state.get("fast_through_ms", 0))
        cutoff = min(previous, started) - FAST_OVERLAP_MS if previous else started - FAST_BOOTSTRAP_MS
        retry_ids = set(opencode_state.get("fast_retry_ids", []))
        # Read one consistent SQLite snapshot; publish the start, not the end,
        # so updates arriving during this pass are eligible next time.
        conn.execute("BEGIN")
        rows = cursor.execute(query + " WHERE time_updated >= ? OR time_created >= ?" + order, (cutoff, cutoff)).fetchall()
        seen = {row["id"] for row in rows}
        rows.extend(row for session_id in sorted(retry_ids - seen) if (row := cursor.execute(
            query + " WHERE id = ?", (session_id,)
        ).fetchone()) is not None)
    else:
        rows = cursor.execute(query + order).fetchall()
    next_retries: set[str] = set()

    exported = 0
    scanned = 0
    overwritten = 0
    skipped_shrunk = 0
    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
    # Each source session is processed once; newly written files are already
    # considered by the live filename collision checks for subsequent sessions.
    archive_index = ArchiveClaimIndex(output_dir)

    for row in rows:
        scanned += 1
        session_id = row["id"]
        title = (row["title"] or "").strip() or "Untitled"
        session_time = int(row["time_created"] or 0)

        if should_skip_session(title):
            continue
        if since_date and ms_to_date(session_time) < str(since_date):
            continue

        entry = session_entries.get(session_id)
        watermark = int(entry.get("watermark", default_watermark)) if isinstance(entry, dict) else default_watermark
        activity_max = _session_activity_max(conn, session_id, include_updates=fast)
        if not full and session_id not in retry_ids and activity_max <= watermark:
            # Cold session: record the probed watermark so the next run skips
            # the lookups. Retried sessions keep their watermark untouched.
            if not dry_run and entry is None:
                session_entries[session_id] = {"watermark": watermark}
            continue

        messages, models, user_count, ceiling, settled = load_opencode_session_messages(conn, session_id)
        if fast and not settled:
            next_retries.add(session_id)
        # The shared watermark must stay in the creation-time domain used by
        # the regular reconciliation; an edit timestamp must not hide a later part.
        created_activity = _session_activity_max(conn, session_id) if settled else ceiling
        if user_count == 0:
            if settled and not dry_run:
                # Settled and nothing renderable: mark the session processed.
                session_entries[session_id] = {"watermark": max(watermark, created_activity)}
            # Unsettled: text may still land; the watermark stays untouched so
            # the run after it commits re-renders the session.
            continue

        record = SessionRecord(
            source="opencode",
            session_id=session_id,
            title=title,
            date=ms_to_date(session_time),
            messages=messages,
            project_directory=row["directory"] or "",
            models_used=models,
        )
        output_path = _resolve_archive_path(
            output_dir, session_entries, session_id, record, dry_run=dry_run, archive_index=archive_index
        )
        candidate_bytes = render_markdown(record).encode("utf-8")
        wrote = False
        if output_path.exists():
            existing_bytes = output_path.read_bytes()
            if len(candidate_bytes) < len(existing_bytes):
                # The on-disk source lost history relative to the archive
                # (truncated transcript). Keep the bigger archive file and
                # keep the session retryable; do not touch its watermark.
                skipped_shrunk += 1
                if fast:
                    next_retries.add(session_id)
                exported += 1
                continue
            if existing_bytes != candidate_bytes:
                overwritten += 1
                wrote = True
            # byte-identical re-emits write nothing (no mtime churn)
        else:
            wrote = True
        # Monotonic watermark: a settled export may advance up to the
        # session's message+part activity maximum; an unsettled one keeps the
        # prior value so the completing turn re-renders.
        new_watermark = max(watermark, created_activity)
        if wrote and not dry_run:
            atomic_write_archive(output_path, candidate_bytes)
        if not dry_run:
            session_entries[session_id] = {
                "watermark": int(new_watermark),
                "output_file": output_path.name,
            }
        exported += 1

    conn.close()
    if fast and not dry_run:
        opencode_state["fast_through_ms"] = started
        opencode_state["fast_retry_ids"] = sorted(next_retries)
    return {
        "source": "opencode",
        "scanned": scanned,
        "exported": exported,
        "overwritten": overwritten,
        "skipped_shrunk": skipped_shrunk,
    }
