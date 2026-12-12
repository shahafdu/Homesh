"""Catalog indexing.

Walks a source and reconciles it into `items` + `replicas`. Filenames and paths are
written as first-class columns, never derived from metadata (ARCHITECTURE.md §2).

Content hashing and metadata extraction are deliberately not done here — they are
separate passes, so a first scan is fast and the folder view becomes usable immediately.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from psycopg.errors import DeadlockDetected
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from .db import get_engine
from .sources.base import PLAYLIST_EXTS, classify
from .sources.local import LocalConnector

log = logging.getLogger("homesh.scanner")

BATCH = 500

# Times a batch is written again after the database broke a deadlock by
# cancelling it. The batch was rolled back whole, so writing it again is safe.
DEADLOCK_RETRIES = 4

# The sources being scanned at this moment. Scans run in this one process, so
# this is the truth about them, where `scan_state` is only what was last
# written down: a second press of Rescan arrives before the first scan has
# recorded anything, and two scans of one folder used to run side by side and
# deadlock on the same rows.
_active: set[UUID] = set()
_active_guard = threading.Lock()


def is_scanning(source_id: UUID) -> bool:
    with _active_guard:
        return source_id in _active


@dataclass
class ScanResult:
    source_id: UUID
    added: int = 0
    updated: int = 0
    vanished: int = 0
    playlists: int = 0
    # Nothing was done: this source was already being scanned.
    skipped: bool = False
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    @property
    def seconds(self) -> float:
        end = self.finished_at or datetime.now(UTC)
        return (end - self.started_at).total_seconds()


INTERRUPTED = "The server restarted during this scan; it is being scanned again."
BROKE_OFF = "The scan stopped part-way: {}"


def _mark_failed(source_id: UUID, why: str) -> None:
    with get_engine().begin() as conn:
        conn.execute(
            text(
                """
                UPDATE sources
                SET scan_state = 'failed', scan_ended_at = now(), scan_error = :why
                WHERE id = :sid AND scan_state = 'running'
                """
            ),
            {"sid": str(source_id), "why": why[:500]},
        )


def close_interrupted() -> int:
    """Release scans that nothing is running any more. Called at startup.

    Scans run in this one server process, so after a restart none is running,
    whatever the table says. A folder left 'running' was never scanned again:
    the schedule, Drive's change feed and the Rescan button all wait for a
    running scan to finish, and this one never would. Folders sat like that
    for months, with new files never appearing. They are left with no end
    time, which makes them due at once.
    """
    with get_engine().begin() as conn:
        return conn.execute(
            text(
                """
                UPDATE sources
                SET scan_state = 'failed', scan_ended_at = NULL, scan_error = :why
                WHERE scan_state = 'running'
                """
            ),
            {"why": INTERRUPTED},
        ).rowcount


def scan_source(source_id: UUID, connector: LocalConnector) -> ScanResult:
    """Scan one source, once at a time, and never leave it marked running."""
    with _active_guard:
        if source_id in _active:
            log.info("already scanning this source; not starting a second scan")
            return ScanResult(
                source_id=source_id, skipped=True, finished_at=datetime.now(UTC)
            )
        _active.add(source_id)
    try:
        return _scan_source(source_id, connector)
    except BaseException as exc:
        try:
            _mark_failed(source_id, BROKE_OFF.format(exc or type(exc).__name__))
        except Exception:  # noqa: BLE001
            log.warning("could not record a failed scan", exc_info=True)
        raise
    finally:
        with _active_guard:
            _active.discard(source_id)


def _scan_source(source_id: UUID, connector: LocalConnector) -> ScanResult:
    result = ScanResult(source_id=source_id)

    if not connector.available:
        result.errors.append("source unavailable")
        result.finished_at = datetime.now(UTC)
        with get_engine().begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE sources
                    SET scan_state = 'failed', scan_ended_at = now(),
                        scan_error = 'the source could not be reached'
                    WHERE id = :sid
                    """
                ),
                {"sid": str(source_id)},
            )
        return result

    engine = get_engine()
    seen: set[tuple[str, str]] = set()
    batch: list[dict] = []

    def progress(**fields) -> None:
        """Publish where the scan has got to.

        Its own transaction, committed as it goes: a scan of nine thousand Drive
        files takes minutes, and progress nobody can read until the end is not
        progress. Failures here are swallowed — reporting must never be what
        breaks a scan.
        """
        sets = ", ".join(f"{k} = :{k}" for k in fields)
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(f"UPDATE sources SET {sets} WHERE id = :sid"),  # noqa: S608
                    {**fields, "sid": str(source_id)},
                )
        except Exception:  # noqa: BLE001
            log.debug("could not record scan progress", exc_info=True)

    progress(
        scan_state="running",
        scan_started_at=datetime.now(UTC),
        scan_ended_at=None,
        scan_seen=0,
        scan_added=0,
        scan_error=None,
    )

    def flush() -> None:
        """Write the batch, again if the database cancelled it over a deadlock.

        One item can have copies in two sources, so scans of two folders can
        still want the same rows in opposite orders.
        """
        if not batch:
            return
        for attempt in range(DEADLOCK_RETRIES + 1):
            try:
                added, updated = write_batch()
                break
            except OperationalError as exc:
                if attempt == DEADLOCK_RETRIES or not isinstance(exc.orig, DeadlockDetected):
                    raise
                log.info("a batch met a deadlock; writing it again")
        result.added += added
        result.updated += updated
        batch.clear()

    def write_batch() -> tuple[int, int]:
        added = updated = 0
        with engine.begin() as conn:
            for row in batch:
                # One statement per file keeps the reconcile logic legible; the volumes
                # here (tens of thousands) do not justify anything cleverer yet.
                existing = conn.execute(
                    text(
                        """
                        SELECT id, item_id FROM replicas
                        WHERE source_id = :sid AND dir_path = :dir AND filename = :name
                        """
                    ),
                    {"sid": str(source_id), "dir": row["dir"], "name": row["name"]},
                ).first()

                if existing is None:
                    item_id = conn.execute(
                        text(
                            """
                            INSERT INTO items (kind, size_bytes, created_at)
                            VALUES (CAST(:kind AS item_kind), :size, :mtime)
                            RETURNING id
                            """
                        ),
                        {"kind": row["kind"], "size": row["size"], "mtime": row["mtime"]},
                    ).scalar_one()

                    conn.execute(
                        text(
                            """
                            INSERT INTO replicas
                                (item_id, source_id, dir_path, filename, ext, mtime,
                                 available, remote_id, content_md5)
                            VALUES (:iid, :sid, :dir, :name, :ext, :mtime, TRUE, :remote,
                                    decode(:md5, 'hex'))
                            """
                        ),
                        {
                            "iid": str(item_id),
                            "sid": str(source_id),
                            "dir": row["dir"],
                            "name": row["name"],
                            "ext": row["ext"],
                            "mtime": row["mtime"],
                            "remote": row["remote_id"],
                            "md5": row["content_md5"],
                        },
                    )
                    added += 1
                else:
                    conn.execute(
                        text(
                            """
                            UPDATE replicas
                            SET mtime = :mtime, available = TRUE,
                                remote_id = coalesce(:remote, remote_id),
                                -- A fingerprint the source now offers, or the
                                -- one already worked out by reading the file.
                                -- Never cleared by a source that does not know:
                                -- local disk never knows, and a rescan must not
                                -- throw away a hash that cost 53 GB of reading.
                                content_md5 = coalesce(decode(:md5, 'hex'), content_md5)
                            WHERE id = :rid
                            """
                        ),
                        {"mtime": row["mtime"], "remote": row["remote_id"],
                         "md5": row["content_md5"], "rid": str(existing[0])},
                    )
                    # Kind as well as size: the classifier improves over time, and
                    # a file catalogued as "other" under an older version should
                    # not stay that way for the life of the library. Five family event
                    # tapes sat unopenable for exactly this reason.
                    #
                    # Only where something differs. On a rescan almost nothing
                    # does, and an untouched row is not locked.
                    conn.execute(
                        text(
                            """
                            UPDATE items
                            SET size_bytes = :size, kind = CAST(:kind AS item_kind)
                            WHERE id = :iid
                              AND (size_bytes IS DISTINCT FROM :size
                                   OR kind IS DISTINCT FROM CAST(:kind AS item_kind))
                            """
                        ),
                        {"size": row["size"], "kind": row["kind"], "iid": str(existing[1])},
                    )
                    updated += 1
        return added, updated

    for dir_path, entry in connector.walk():
        kind, ext = classify(entry.name)
        if ext in PLAYLIST_EXTS:
            # Catalogued as a file, but imported as a playlist in a later pass (§5.2).
            result.playlists += 1

        seen.add((dir_path, entry.name))
        batch.append(
            {
                "dir": dir_path,
                "name": entry.name,
                "ext": ext,
                "kind": kind,
                "size": entry.size,
                "mtime": entry.mtime,
                # The provider's own handle for this file. Free here — the walk
                # already has it — and it saves translating a path into an id
                # later, which for Drive means listing every folder on the way.
                "remote_id": entry.remote_id,
                # Drive hands this over with the listing; local disk cannot, and
                # is fingerprinted later and only where it might matter.
                "content_md5": entry.content_md5,
            }
        )
        if len(batch) >= BATCH:
            flush()
            progress(scan_seen=len(seen), scan_added=result.added)

    flush()
    progress(scan_seen=len(seen), scan_added=result.added)

    # Anything previously indexed but no longer present is marked unavailable rather
    # than deleted: it may be a file the user moved, and the catalog is more useful
    # remembering it existed than silently forgetting (§3.3).
    with engine.begin() as conn:
        rows = conn.execute(
            text("SELECT id, dir_path, filename FROM replicas WHERE source_id = :sid"),
            {"sid": str(source_id)},
        ).all()

        gone = [str(r[0]) for r in rows if (r[1], r[2]) not in seen]
        if gone:
            conn.execute(
                text("UPDATE replicas SET available = FALSE WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": gone},
            )
            result.vanished = len(gone)

        conn.execute(
            text("UPDATE sources SET last_seen_at = now() WHERE id = :sid"),
            {"sid": str(source_id)},
        )

    result.finished_at = datetime.now(UTC)
    progress(
        scan_state="done",
        scan_ended_at=result.finished_at,
        scan_seen=len(seen),
        scan_added=result.added,
    )
    log.info(
        "scan complete: +%d ~%d -%d (%d playlists) in %.1fs",
        result.added,
        result.updated,
        result.vanished,
        result.playlists,
        result.seconds,
    )
    return result
