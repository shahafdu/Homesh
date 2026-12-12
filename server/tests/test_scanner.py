"""Catalog indexing."""

from __future__ import annotations

from sqlalchemy import text

from app.scanner import scan_source
from app.sources.base import classify
from app.sources.local import LocalConnector


def test_scan_indexes_every_file(db, source):
    sid, _prefix, root = source
    # Derived, not hardcoded: the fixture grows as tests need new cases, and a
    # literal here silently turns that into an unrelated failure.
    expected = sum(1 for p in root.rglob("*") if p.is_file())
    result = scan_source(sid, LocalConnector(root))

    assert result.added == expected
    assert result.errors == []
    assert result.playlists == 1  # oldies.m3u

    with db.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM replicas WHERE source_id = :s"), {"s": str(sid)}
        ).scalar_one()
    assert count == expected


def test_rescan_creates_no_duplicates(db, source):
    """The scanner reconciles; running it twice must not double the catalog."""
    sid, _prefix, root = source
    expected = sum(1 for p in root.rglob("*") if p.is_file())
    scan_source(sid, LocalConnector(root))
    again = scan_source(sid, LocalConnector(root))

    assert again.added == 0
    assert again.updated == expected

    with db.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM replicas WHERE source_id = :s"), {"s": str(sid)}
        ).scalar_one()
    assert count == expected


def test_vanished_files_are_marked_not_deleted(db, source):
    """A file that disappears stays in the catalog, flagged unavailable.

    Deleting the row would lose the fact that it ever existed, which is exactly
    what makes the catalog useful when the RAID is powered off.
    """
    sid, _prefix, root = source
    scan_source(sid, LocalConnector(root))

    (root / "Docs" / "notes.md").unlink()
    result = scan_source(sid, LocalConnector(root))

    assert result.vanished == 1
    with db.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT available FROM replicas
                WHERE source_id = :s AND filename = 'notes.md'
                """
            ),
            {"s": str(sid)},
        ).first()
    assert row is not None, "row was deleted instead of marked unavailable"
    assert row[0] is False


def test_unavailable_source_reports_rather_than_raising(db, source, tmp_path):
    sid, _prefix, _root = source
    result = scan_source(sid, LocalConnector(tmp_path / "does-not-exist"))
    assert result.errors == ["source unavailable"]
    assert result.added == 0


class TestClassify:
    """Extension handling. Unknown extensions are kept, never dropped."""

    def test_known_kinds(self):
        assert classify("song.mp3") == ("audio", "mp3")
        assert classify("clip.mkv") == ("video", "mkv")
        assert classify("snap.HEIC") == ("photo", "heic")
        assert classify("manual.pdf") == ("doc", "pdf")

    def test_uppercase_extension_normalises(self):
        assert classify("DSC_0042.MOV") == ("video", "mov")

    def test_unknown_extension_is_kept_as_other(self):
        assert classify("weird.xyz") == ("other", "xyz")

    def test_no_extension(self):
        assert classify("README") == ("other", "")

    def test_unicode_filename(self):
        kind, ext = classify("שיר בעברית.mp3")
        assert (kind, ext) == ("audio", "mp3")


def _state(db, sid):
    with db.connect() as conn:
        return conn.execute(
            text("SELECT scan_state, scan_ended_at, scan_error FROM sources WHERE id = :s"),
            {"s": str(sid)},
        ).one()


def test_a_scan_that_breaks_is_not_left_running(db, source):
    """A folder left 'running' is never scanned again: everything waits for it."""
    import pytest

    sid, _prefix, root = source

    class Breaks(LocalConnector):
        def walk(self):
            yield from list(super().walk())[:2]
            raise OSError("the drive went away")

    with pytest.raises(OSError):
        scan_source(sid, Breaks(root))
    state, _ended, error = _state(db, sid)
    assert state == "failed"
    assert "the drive went away" in error


def test_scans_cut_off_by_a_restart_are_released_and_due(db, source):
    from datetime import timedelta

    from app.scanner import INTERRUPTED, close_interrupted
    from app.upkeep import _due

    sid, _prefix, root = source
    scan_source(sid, LocalConnector(root))
    with db.begin() as conn:
        conn.execute(
            text("UPDATE sources SET scan_state = 'running', scan_ended_at = NULL WHERE id = :s"),
            {"s": str(sid)},
        )
    assert sid not in [s for s, _n in _due(timedelta(hours=24))]

    assert close_interrupted() == 1
    state, ended, error = _state(db, sid)
    assert (state, ended, error) == ("failed", None, INTERRUPTED)
    assert sid in [s for s, _n in _due(timedelta(hours=24))]
    assert close_interrupted() == 0


def test_a_second_scan_of_a_folder_being_scanned_does_nothing(db, source):
    """Rescan pressed twice ran two scans side by side, and they deadlocked."""
    from app.scanner import is_scanning

    sid, _prefix, root = source
    second = []

    class PressedAgain(LocalConnector):
        def walk(self):
            assert is_scanning(sid)
            second.append(scan_source(sid, LocalConnector(root)))
            yield from super().walk()

    first = scan_source(sid, PressedAgain(root))
    assert second[0].skipped and second[0].added == 0
    assert not first.skipped and first.added > 0
    assert _state(db, sid)[0] == "done"
    assert not is_scanning(sid)


def test_a_rescan_waits_for_no_unchanged_item(db, source):
    """A file kept in two folders is one item, so scans of both can want it.

    An item that has not changed is not written, so it is not locked: here
    another transaction holds every item, and the rescan finishes regardless.
    """
    import threading

    sid, _prefix, root = source
    scan_source(sid, LocalConnector(root))
    done = []
    with db.begin() as conn:
        conn.execute(text("SELECT id FROM items FOR UPDATE"))
        worker = threading.Thread(
            target=lambda: done.append(scan_source(sid, LocalConnector(root)))
        )
        worker.start()
        worker.join(20)
        finished = not worker.is_alive()
    worker.join(20)
    assert finished
    assert done[0].updated > 0


def test_a_batch_cancelled_over_a_deadlock_is_written_again(db, source, monkeypatch):
    """The rescan and another transaction take two items in opposite orders."""
    import threading

    from app import scanner

    sid, _prefix, root = source
    scan_source(sid, LocalConnector(root))
    with db.begin() as conn:
        # Every size differs, so the rescan has to write every item.
        conn.execute(text("UPDATE items SET size_bytes = -1"))
    with db.connect() as conn:
        ids = dict(conn.execute(text("SELECT filename, item_id FROM replicas")).all())

    class Ordered(LocalConnector):
        def walk(self):
            yield from sorted(super().walk(), key=lambda e: e[1].name)

    first, last = sorted(ids)[0], sorted(ids)[-1]
    said = []
    monkeypatch.setattr(scanner.log, "info", lambda msg, *a: said.append(msg))
    done = []
    with db.connect() as conn:
        trans = conn.begin()
        # The scan is the one to notice and be cancelled, not this side.
        conn.execute(text("SET LOCAL deadlock_timeout = '30s'"))
        lock = text("SELECT id FROM items WHERE id = :i FOR UPDATE")
        conn.execute(lock, {"i": str(ids[last])})
        worker = threading.Thread(target=lambda: done.append(scan_source(sid, Ordered(root))))
        worker.start()
        worker.join(0.5)  # the scan now holds the first item and waits for the last
        conn.execute(lock, {"i": str(ids[first])})
        trans.commit()
    worker.join(20)
    assert "a batch met a deadlock; writing it again" in said
    assert done and done[0].updated == len(ids)
    assert _state(db, sid)[0] == "done"
