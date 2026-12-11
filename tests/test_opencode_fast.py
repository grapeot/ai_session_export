import json
import sqlite3

import pytest

from ai_session_export import cli
from ai_session_export.sources import opencode
from ai_session_export.state import state_lock
from ai_session_export.utils import atomic_write_archive
from pathlib import Path


NOW = 1_800_000_000_000


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode.time, "time_ns", lambda: NOW * 1_000_000)
    path = tmp_path / "opencode.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, directory TEXT,
                                  time_created INTEGER, time_updated INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
                                  time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                               time_created INTEGER, time_updated INTEGER, data TEXT);
        """)
    return path


def seed(conn, name, updated, *, text=True):
    created = NOW - 10 * 3_600_000
    conn.execute("INSERT INTO session VALUES (?, ?, '', ?, ?)", (name, name, created, updated))
    conn.execute("INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                 (name, name, updated, updated, json.dumps({"role": "user"})))
    if text:
        add_part(conn, name, updated)


def add_part(conn, name, timestamp):
    conn.execute("INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
                 (name, name, name, timestamp, timestamp, json.dumps({"type": "text", "text": name})))


def run(tmp_path, db, state, *, dry=False):
    return opencode.export_opencode(tmp_path / "out", state, db_path=db,
                                   full=False, dry_run=dry, since_date=None, fast=True)


def test_fast_filters_before_transcript_checks_and_dry_run_does_not_write(tmp_path, db):
    with sqlite3.connect(db) as conn:
        seed(conn, "Old resumed", NOW - 1000)
        seed(conn, "Cold history", NOW - 3 * 3_600_000)
    state = {"opencode": {"sessions": {}}}
    assert run(tmp_path, db, state, dry=True)["scanned"] == 1
    assert not (tmp_path / "out").exists()
    assert "fast_through_ms" not in state["opencode"]
    assert run(tmp_path, db, state)["exported"] == 1
    assert state["opencode"]["fast_through_ms"] == NOW
    assert set(state["opencode"]["sessions"]) == {"Old resumed"}


def test_fast_catches_up_from_cursor_and_retries_outside_overlap(tmp_path, db, monkeypatch):
    with sqlite3.connect(db) as conn:
        seed(conn, "Needs retry", NOW - 500, text=False)
    state = {"opencode": {"sessions": {}}}
    assert run(tmp_path, db, state)["exported"] == 0
    assert state["opencode"]["fast_retry_ids"] == ["Needs retry"]
    tomorrow = NOW + 24 * 3_600_000
    monkeypatch.setattr(opencode.time, "time_ns", lambda: tomorrow * 1_000_000)
    delayed = NOW - 2 * 3_600_000
    with sqlite3.connect(db) as conn:
        seed(conn, "After previous run", NOW + 3000)
        add_part(conn, "Needs retry", delayed)
        conn.execute("UPDATE session SET time_updated = ? WHERE id = 'Needs retry'", (delayed,))
    assert run(tmp_path, db, state)["exported"] == 2
    assert state["opencode"]["fast_retry_ids"] == []
    assert state["opencode"]["fast_through_ms"] == tomorrow


def test_diary_cli_profile_is_limited_to_the_three_sources(tmp_path, db):
    results = cli.run_export("diary", full=False, dry_run=True, base_dir=tmp_path,
                             state_file=tmp_path / "state", opencode_db=db,
                             claude_project_dirs=(tmp_path / "missing",),
                             claude_history_files=(tmp_path / "missing",),
                             antigravity_brain_dir=tmp_path / "missing",
                             opencode_fast=True)
    assert [r["source"] for r in results] == ["opencode", "claude_code", "antigravity"]
    assert not (tmp_path / "state").exists()


def test_fast_edit_does_not_hide_late_part_from_regular_scan(tmp_path, db):
    created = NOW - 5000
    with sqlite3.connect(db) as conn:
        seed(conn, "Edited", created)
        conn.execute("UPDATE part SET time_updated = ?", (NOW,))
    state = {"opencode": {"sessions": {}}}
    assert run(tmp_path, db, state)["exported"] == 1
    assert state["opencode"]["sessions"]["Edited"]["watermark"] == created
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO part VALUES ('late', 'Edited', 'Edited', ?, ?, ?)",
                     (NOW - 2000, NOW, json.dumps({"type": "text", "text": "Late addition"})))
    result = opencode.export_opencode(tmp_path / "out", state, db_path=db,
                                      full=False, dry_run=False, since_date=None)
    assert result["exported"] == 1
    assert "Late addition" in next((tmp_path / "out").glob("*.md")).read_text()


def test_state_lock_rejects_second_writer_without_blocking_dry_run(tmp_path):
    import os

    if os.name != "posix":
        pytest.skip("POSIX state lock")
    path = tmp_path / "state"
    with state_lock(path, dry_run=False):
        with state_lock(path, dry_run=True):
            assert not path.exists()
        with pytest.raises(BlockingIOError), state_lock(path, dry_run=False):
            pytest.fail("a second writer was allowed")


def test_interrupted_archive_publish_leaves_previous_file(tmp_path, monkeypatch):
    output = tmp_path / "session.md"
    output.write_bytes(b"complete original archive")

    def fail_replace(self, target):
        raise OSError("injected publish failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="injected"):
            atomic_write_archive(output, b"replacement")
    assert output.read_bytes() == b"complete original archive"
    assert list(tmp_path.iterdir()) == [output]
    atomic_write_archive(output, b"replacement")
    assert output.read_bytes() == b"replacement"
