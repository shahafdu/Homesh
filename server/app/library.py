"""Browsing, searching and source management.

Everything here reads the *catalog*, not the source. That is deliberate: browsing and
search keep working with the RAID powered off, which is the whole availability
argument (ARCHITECTURE.md §3.3).
"""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import text

from .access import can_read, library_scope, visible
from .config import get_settings
from .db import get_engine
from .metadata import extract_for_source
from .scanner import is_scanning, scan_source
from .security import CurrentUser, require_user
from .sources.local import LocalConnector

log = logging.getLogger("homesh.library")
router = APIRouter(prefix="/api", tags=["library"])


def register_sources() -> None:
    """Upsert every configured source at startup.

    Idempotent, so restarts, added roots and newly shared Drive folders all do
    the right thing.
    """
    _register_local()
    _register_drive()


# Folders granted from the PC, one directory each, read-only.
#
# This is the whole local-source mechanism, and the shape is deliberate: the
# server sees the folders it has been given and has no way to look at anything
# else. It is the same bargain as a Drive folder shared with the Homesh account
# -- you grant it where it lives, and what you did not grant is not merely
# hidden but unreachable.
#
# It went through a version that mounted the whole of C: and let an
# administrator browse it in the app. That is what most media servers do, and it
# was rejected for a good reason: adding a folder is a one-time act performed at
# the machine, so the convenience of doing it from a phone was never worth the
# server being able to see the entire disk for the rest of its life.
LIBRARY_MOUNTS = Path("/library")

# What to call each kind of source in the interface. Plain words rather than the
# database's own: "gdrive" is what the column says and not what anybody calls it.
WHERE = {
    "local": "on this PC",
    "gdrive": "Google Drive",
    "takeout": "Google Takeout",
}


def _register_mounted() -> None:
    """Register each folder mounted under /library."""
    if not LIBRARY_MOUNTS.is_dir():
        return

    with get_engine().begin() as conn:
        for folder in sorted(LIBRARY_MOUNTS.iterdir()):
            try:
                usable = folder.is_dir()
            except OSError:
                # A mount whose drive went away answers ENODEV rather than
                # False, and the exception would take the whole registration
                # down -- including the Drive folders, which need no disk at
                # all. Same trap as `LocalConnector.available`; it was worth
                # finding once.
                usable = False
            if not usable or folder.name.startswith("."):
                continue
            prefix = f"/local/{folder.name.lower()}"
            conn.execute(
                text(
                    """
                    INSERT INTO sources (kind, name, mount_prefix, remote_id)
                    VALUES ('local', :name, :prefix, :root)
                    ON CONFLICT (mount_prefix)
                    DO UPDATE SET name = EXCLUDED.name, remote_id = EXCLUDED.remote_id
                    """
                ),
                {"name": folder.name, "prefix": prefix, "root": str(folder)},
            )
            log.info("source %s -> %s", prefix, folder)


def _register_local() -> None:
    _register_mounted()

    settings = get_settings()
    roots = settings.parsed_media_roots
    if not roots:
        return

    with get_engine().begin() as conn:
        for name, root in roots:
            prefix = f"/local/{name.lower()}"
            conn.execute(
                text(
                    """
                    INSERT INTO sources (kind, name, mount_prefix)
                    VALUES ('local', :name, :prefix)
                    ON CONFLICT (mount_prefix) DO UPDATE SET name = EXCLUDED.name
                    """
                ),
                {"name": name, "prefix": prefix},
            )
            reachable = LocalConnector(root).available
            log.info("source %s -> %s (%s)", prefix, root,
                     "reachable" if reachable else "NOT REACHABLE")


def _slug(name: str) -> str:
    """A stable, URL-safe mount name.

    Folder names here are frequently not Latin — Hebrew or Arabic, say — so a
    naive ASCII slug would collapse several folders to the same empty string.
    Non-ASCII names keep their characters; only path separators are replaced.
    """
    cleaned = name.strip().replace("/", "-").replace("\\", "-")
    return "-".join(cleaned.split()).lower() or "folder"


def _register_drive() -> None:
    """Register each Drive folder shared with the service account.

    Discovery rather than configuration: share a folder in Drive and it appears
    here on the next restart, with nothing to edit.
    """
    from pathlib import Path

    from .sources.gdrive import DriveError, shared_folders

    key = Path(get_settings().gdrive_key_file)
    if not key.is_file():
        log.info("no Drive key at %s — Drive not configured", key)
        return

    try:
        folders = shared_folders(key)
    except DriveError as exc:
        log.warning("could not list Drive folders: %s", exc)
        return

    if not folders:
        log.info("Drive key present but no folders are shared with it yet")
        return

    # The folder backups are pushed into is not a library.
    #
    # Discovery is deliberately indiscriminate -- share a folder and it appears
    # -- which is right for media and wrong for the one folder this server puts
    # things *into*. Left alone it registers as a source, gets scanned, and puts
    # a row of encrypted backups in somebody's library.
    reserved = get_settings().backup_folder.strip().casefold()

    with get_engine().begin() as conn:
        for folder_id, name in folders:
            if reserved and name.strip().casefold() == reserved:
                log.info("skipping %s: it is where backups go, not a library", name)
                continue
            prefix = f"/drive/{_slug(name)}"
            conn.execute(
                text(
                    """
                    INSERT INTO sources (kind, name, mount_prefix, remote_id)
                    VALUES ('gdrive', :name, :prefix, :rid)
                    ON CONFLICT (mount_prefix) DO UPDATE
                    SET name = EXCLUDED.name, remote_id = EXCLUDED.remote_id
                    """
                ),
                {"name": name, "prefix": prefix, "rid": folder_id},
            )
            log.info("source %s -> Drive folder %r", prefix, name)


@router.post("/sources/discover", status_code=status.HTTP_202_ACCEPTED)
async def discover_sources(user: CurrentUser = Depends(require_user)) -> dict:
    """Look for folders that have been shared with this server since it started.

    Sharing a folder with the Homesh account is how a folder is added — there is
    no upload, and nothing to point at a path. But discovery only ran at startup,
    so a folder shared this afternoon stayed invisible until the next restart,
    with nothing in the interface to say so or to hurry it along.
    """
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")

    before = _source_names()
    await asyncio.to_thread(register_sources)
    after = _source_names()

    added = sorted(after - before)
    log.info("discovery found %d new source(s)", len(added))
    return {"added": added, "total": len(after)}


def _source_names() -> set[str]:
    with get_engine().connect() as conn:
        return {r[0] for r in conn.execute(text("SELECT mount_prefix FROM sources")).all()}


# ── Removing a folder that was granted ───────────────────────────────────────


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_source(source_id: UUID, user: CurrentUser = Depends(require_user)) -> None:
    """Forget a source. The files are not touched -- nothing here can touch them.

    Granting a folder happens on the PC, where the folder is. Withdrawing it can
    happen here, because forgetting needs no access to anything. The mount stays
    until somebody removes it on the PC too, which is the honest order: this is
    the catalog letting go, not the grant being revoked.
    """
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")

    with get_engine().begin() as conn:
        gone = conn.execute(
            text("DELETE FROM sources WHERE id = :id RETURNING mount_prefix"),
            {"id": str(source_id)},
        ).scalar_one_or_none()

    if gone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such source")

    forget_connectors()
    log.info("removed source %s", gone)


# What is known about each source, and when it was learned.
#
# Asking a source whether it is there is cheap for a folder on this machine -- a
# stat -- and expensive for Drive: an API call, measured at 0.8 to 1.1 seconds
# when the connector's own minute of memory has lapsed. That was fine while the
# question was only asked before playing something, and became the cost of
# *browsing* when listings started saying which folders are offline: opening the
# root asked all five Drive folders in turn, so a listing took four seconds.
# Reported as the phone app being laggy between folders, and rightly.
#
# So a listing never waits on the network. It is answered from what was last
# learned, and a refresh runs behind the request.
_reach: dict[object, tuple[bool, float]] = {}
_refreshing: set[object] = set()

# Worth refreshing after this, and too old to trust after that. A drive switched
# off is noticed within a minute of somebody looking, which is what the tag on a
# folder is for; nothing waits for the answer except the first look of all.
REACH_FRESH = 60.0
REACH_STALE = 600.0

_reach_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="reachability")


def _ask_source(source_id) -> bool:
    """The real question, which may take a second. Never raises -- a drive that
    has been switched off answers ENODEV rather than False, and this is the one
    place that most wants an answer."""
    try:
        connector = connector_for(source_id)
        return bool(connector and connector.available)
    except Exception:  # noqa: BLE001
        return False


def _remember(source_id) -> bool:
    answer = _ask_source(source_id)
    _reach[source_id] = (answer, time.monotonic())
    return answer


def _refresh_soon(source_id) -> None:
    if source_id in _refreshing:
        return
    _refreshing.add(source_id)

    def work() -> None:
        try:
            _remember(source_id)
        finally:
            _refreshing.discard(source_id)

    try:
        _reach_pool.submit(work)
    except RuntimeError:  # pragma: no cover - at shutdown
        _refreshing.discard(source_id)


def _reachable(source_id) -> bool:
    """Whether this source can be read, as far as is known without waiting.

    Fresh enough: answered from memory. Going stale: answered from memory and a
    refresh is started behind the request. Older than that, or never asked:
    asked properly, which is the only call that can be slow.
    """
    known = _reach.get(source_id)
    if known is None:
        return _remember(source_id)

    answer, learned = known
    age = time.monotonic() - learned
    if age >= REACH_STALE:
        return _remember(source_id)
    if age >= REACH_FRESH:
        _refresh_soon(source_id)
    return answer


def forget_reachability() -> None:
    """For tests, and for a source that has just been added or removed."""
    _reach.clear()


def playable_now(conn, item_ids) -> set:
    """Which of these items have a copy that can actually be read at this moment.

    `replicas.available` is not that. It says the file was there at the last
    scan, and a scan of a switched-off RAID is refused rather than run -- so a
    whole folder on a powered-down drive kept saying available, the interface
    offered every file in it, and pressing play set the player walking through
    the queue one failure at a time, which from the sofa was twenty seconds of
    a frozen app.

    A file is playable when any copy of it is available on a source that answers
    now. Something that is on the RAID *and* on Drive still plays with the RAID
    off, which is the point of having joined them.
    """
    ids = [str(i) for i in item_ids]
    if not ids:
        return set()
    rows = conn.execute(
        text(
            "SELECT item_id, source_id FROM replicas "
            "WHERE item_id = ANY(CAST(:ids AS uuid[])) AND available"
        ),
        {"ids": ids},
    ).all()
    answers: dict = {}
    playable = set()
    for item_id, source_id in rows:
        if source_id not in answers:
            answers[source_id] = _reachable(source_id)
        if answers[source_id]:
            playable.add(str(item_id))
    return playable


@router.get("/sources")
async def list_sources(user: CurrentUser = Depends(require_user)) -> list[dict]:
    """The folders this account can reach, and how their scans went.

    Filtered like every other listing: a folder kept back from an account is
    not named to it here either. Scan errors are for administrators, who are
    the ones who can do something about them, and they can name paths.
    """
    scope = None if user.is_admin else library_scope(user.id)
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT s.id, s.kind::text, s.name, s.mount_prefix, s.last_seen_at,
                       count(r.id) FILTER (WHERE r.available) AS files,
                       s.scan_state, s.scan_seen, s.scan_added, s.scan_error,
                       s.scan_started_at
                FROM sources s
                LEFT JOIN replicas r ON r.source_id = s.id
                GROUP BY s.id
                ORDER BY s.mount_prefix
                """
            )
        ).all()

    listed = [
        {
            "id": str(r[0]),
            "kind": r[1],
            "name": r[2],
            "mount_prefix": r[3],
            "last_seen_at": r[4].isoformat() if r[4] else None,
            "files": r[5],
            # Never scanned is a different state from scanned-and-empty, and the
            # two looked identical before — which is how a folder sat at zero
            # files without anybody noticing it had simply never run.
            #
            # Asked now rather than remembered. The storage here is meant to be
            # switched off, and a folder on a drive that is not spinning is a
            # different thing from a folder that is empty or gone -- the catalog
            # keeps working either way, and only playing a file that lives only
            # there is blocked. Saying which is the difference between "it is
            # broken" and "the RAID is off".
            "online": _reachable(r[0]),
            "scan": {
                "state": r[6],
                "seen": r[7],
                "added": r[8],
                "error": r[9],
                "started_at": r[10].isoformat() if r[10] else None,
            },
        }
        for r in rows
        if scope is None or visible(r[3], scope)
    ]
    if scope is not None:
        for source in listed:
            source["scan"] = {**source["scan"], "error": None, "seen": None, "added": None}
    return listed


@router.get("/browse")
async def browse(
    path: str = Query("", description="Virtual path, e.g. /local/raid/Music"),
    user: CurrentUser = Depends(require_user),
) -> dict:
    """List one level of the unified namespace.

    At the root this returns the mounted sources; deeper it returns real directories
    and files, filename first (§2, principles 1 and 2).
    """
    path = "/" + path.strip("/")
    rules = library_scope(user.id)

    with get_engine().connect() as conn:
        sources = conn.execute(
            text(
                "SELECT id, name, mount_prefix, kind::text FROM sources ORDER BY mount_prefix"
            )
        ).all()

        if path == "/":
            return {
                "path": "/",
                "parent": None,
                # A source the person cannot reach into is not listed at all.
                # Absent rather than greyed out: there is nothing to be done
                # about it, so showing it would only invite the question.
                "dirs": [
                    {
                        "name": s[1],
                        "path": s[2],
                        "source": str(s[0]),
                        # Where it lives, said at the root and nowhere else.
                        #
                        # The same folder is frequently in two places -- the copy
                        # on the PC and the copy on Drive -- and both are called
                        # what the folder is called, so the root listed "music"
                        # twice with nothing to tell them apart. Joining the
                        # duplicate *files* underneath them did not help with
                        # that and was never going to: two sources are two
                        # sources however much they hold in common.
                        "where": WHERE.get(s[3], s[3]),
                        # Asked now. A folder on a drive that is switched off is
                        # still browsable and searchable; it says so, rather than
                        # looking identical to one that works.
                        "online": _reachable(s[0]),
                    }
                    for s in sources
                    if visible(s[2], rules)
                ],
                "files": [],
            }

        match = next((s for s in sources if path == s[2] or path.startswith(s[2] + "/")), None)
        if match is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no source mounted at that path")

        if not visible(path, rules):
            # 404 rather than 403: a folder outside your scope should not be
            # confirmed to exist.
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no source mounted at that path")

        source_id, _name, prefix, _kind = match
        rel = path[len(prefix) :].strip("/")

        # Immediate child directories, derived from stored paths.
        dirs = conn.execute(
            text(
                """
                SELECT child FROM (
                    SELECT DISTINCT
                        CASE
                            WHEN :rel = '' THEN split_part(dir_path, '/', 1)
                            ELSE split_part(
                                substring(dir_path FROM char_length(:rel) + 2), '/', 1
                            )
                        END AS child
                    FROM replicas
                    WHERE source_id = :sid
                      AND (:rel = '' OR dir_path = :rel OR dir_path LIKE :rel || '/%')
                      AND dir_path <> :rel
                ) t
                WHERE child <> ''
                ORDER BY child COLLATE natsort
                """
            ),
            {"sid": str(source_id), "rel": rel},
        ).all()

        files = conn.execute(
            text(
                """
                SELECT r.filename, r.ext, r.mtime, r.available,
                       i.id, i.kind::text, i.size_bytes, i.duration_ms,
                       md.meta
                FROM replicas r
                JOIN items i ON i.id = r.item_id
                LEFT JOIN LATERAL (
                    -- One value per key, resolving conflicts by origin. A tag the
                    -- user set beats the file's own, which beats a lookup, which
                    -- beats a model's guess — the precedence principle #1 exists
                    -- to make visible.
                    SELECT jsonb_object_agg(key, value) AS meta
                    FROM (
                        SELECT DISTINCT ON (m.key) m.key, m.value
                        FROM item_metadata m
                        WHERE m.item_id = i.id
                          AND m.key IN ('title', 'artist', 'album', 'albumartist')
                        ORDER BY m.key,
                                 CASE m.origin
                                     WHEN 'user' THEN 0
                                     WHEN 'file' THEN 1
                                     WHEN 'musicbrainz' THEN 2
                                     ELSE 3
                                 END
                    ) best
                ) md ON TRUE
                WHERE r.source_id = :sid AND r.dir_path = :rel
                ORDER BY r.filename COLLATE natsort
                """
            ),
            {"sid": str(source_id), "rel": rel},
        ).all()

        playable = playable_now(conn, [f[4] for f in files])
    online = _reachable(source_id)

    # Up from a source root goes to the namespace root, not to a phantom "/local"
    # that nothing is mounted at.
    parent = "/" if path == prefix else (path.rsplit("/", 1)[0] or "/")
    # Files are only listed where the folder itself is readable; a folder merely
    # on the way to an allowed one shows its subfolders and nothing else.
    readable_here = can_read(path, rules)
    return {
        "path": path,
        "parent": parent,
        # Whether the drive this folder is on is connected. The folder is shown
        # either way; this is what lets the interface say why nothing plays.
        "online": online,
        "dirs": [
            {"name": d[0], "path": f"{path}/{d[0]}"}
            for d in dirs
            if visible(f"{path}/{d[0]}", rules)
        ],
        "files": [] if not readable_here else [
            {
                "item_id": str(f[4]),
                # The filename is the primary label, always. Metadata may add to it,
                # never replace it (§2, principle 1).
                "filename": f[0],
                "ext": f[1],
                "kind": f[5],
                "size": f[6],
                "duration_ms": f[7],
                # Additive only: the filename above is never replaced by these.
                "meta": f[8] or {},
                "mtime": f[2].isoformat() if f[2] else None,
                # Can it be played now -- not whether it was there at the last
                # scan. See playable_now.
                "available": str(f[4]) in playable,
            }
            for f in files
        ],
    }


_PHOTOS_WHERE = """
    SELECT i.id, r.dir_path, r.filename
    FROM replicas r
    JOIN items i ON i.id = r.item_id
    WHERE r.source_id = :sid
      AND i.kind = 'photo'
      AND r.available
      AND (:rel = '' OR r.dir_path = :rel OR r.dir_path LIKE :rel || '/%')
"""

# The order photographs were taken in, as far as the folders record it. Paged,
# so a slideshow can walk a folder of any size and start again at the end
# without ever having asked how big it was.
_PHOTOS_IN_ORDER = (
    _PHOTOS_WHERE
    + " ORDER BY r.dir_path COLLATE natsort, r.filename COLLATE natsort"
    + " OFFSET :off LIMIT :lim"
)

# A random sample of everything, rather than a shuffle of the first slice --
# which would be a random ordering of one corner of the library while claiming
# to be a random ordering of all of it.
#
# The offset is accepted and means little here, which is the honest description:
# every call is an independent draw, so there is no sequence to page through.
# It is taken only so both queries bind the same parameters.
_PHOTOS_AT_RANDOM = _PHOTOS_WHERE + " ORDER BY random() OFFSET :off LIMIT :lim"


@router.get("/slideshow")
def slideshow(
    under: str = Query(..., min_length=1, description="Folder to gather photos from"),
    shuffle: bool = Query(False, description="Sample at random rather than taking the first"),
    offset: int = Query(0, ge=0, description="Skip this many, for paging on and on"),
    count: bool = Query(True, description="Whether to count the folder as well"),
    user: CurrentUser = Depends(require_user),
) -> dict:
    """Every photograph in a folder and everything below it. See gather_photos."""
    return gather_photos(under=under, shuffle=shuffle, offset=offset, count=count, user=user)


def gather_photos(
    *,
    under: str,
    user: CurrentUser,
    shuffle: bool = False,
    offset: int = 0,
    count: bool = True,
) -> dict:
    """Every photograph in a folder and everything below it, in order.

    A plain function with the endpoint above as a thin wrapper, because the room
    code calls this to refill an endless slideshow. Calling the endpoint
    directly appeared to work and was a trap: FastAPI's defaults are Query
    objects, so any argument left out arrived as one and reached the database as
    a parameter it could not adapt. Keyword-only, so nothing can be passed
    positionally into the wrong slot either.

    Recursive because that is how photographs are kept: a year, with months
    inside it, with a weekend inside that. Asking for "2019" and being shown the
    handful of loose files that happen to sit at the top of it, while nine
    hundred in its subfolders are ignored, would be a slideshow of the wrong
    thing.

    Ordered by folder and then filename so that a run through a year arrives in
    the order it happened.

    Bounded, because a large photo library makes the whole list megabytes of
    identifiers to send to a phone. At five seconds each,
    the cap is still fourteen hours of slideshow.

    Shuffling is therefore done *here* when it is asked for, which is the only
    way it can be honest: taking the first ten thousand and shuffling those
    would be a random ordering of one corner of the library while claiming to
    be a random ordering of all of it. A random sample of everything is what
    somebody means by shuffle, and only the database can take one.

    `offset` is how a slideshow runs for ever in order: page through, and when a
    page comes back empty, start again from nothing. That needs no total, which
    is why `count` is optional — an endless slideshow never asks how many there
    are, because it is never going to reach the end.

    Running for ever shuffled needs no offset at all: each call is an
    independent draw, and repeats are expected. Refusing to show a photograph
    twice would mean remembering every one already shown, for a slideshow that
    by definition never finishes.

    A plain `def`: this walks a source that may hold a hundred thousand rows, and
    blocking the event loop stops every stream in the house.
    """
    path = "/" + under.strip("/")
    rules = library_scope(user.id)

    with get_engine().connect() as conn:
        sources = conn.execute(
            text("SELECT id, mount_prefix FROM sources ORDER BY mount_prefix")
        ).all()

    match = next((s for s in sources if path == s[1] or path.startswith(s[1] + "/")), None)
    if match is None or not visible(path, rules):
        # 404 rather than 403: a folder outside your scope should not be
        # confirmed to exist.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no source mounted at that path")

    source_id, prefix = match
    rel = path[len(prefix) :].strip("/")

    if not _reachable(source_id):
        # Said plainly rather than answered with photographs that will not load:
        # a slideshow of a switched-off drive is a black screen with a timer.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "those photographs are on a drive that is not connected right now",
        )

    # Generous enough that nobody meets it in a sitting, small enough to send.
    LIMIT = 10_000

    with get_engine().connect() as conn:
        # Skipped for an endless slideshow, which never reaches the end and so
        # learns nothing from being told how far away it is. Counting 100,000
        # rows to answer a question nobody asked is the sort of thing that makes
        # a photo frame feel slow to start.
        total = None
        if count:
            total = conn.execute(
                text(
                    """
                    SELECT count(*)
                    FROM replicas r JOIN items i ON i.id = r.item_id
                    WHERE r.source_id = :sid AND i.kind = 'photo' AND r.available
                      AND (:rel = '' OR r.dir_path = :rel OR r.dir_path LIKE :rel || '/%')
                    """
                ),
                {"sid": str(source_id), "rel": rel},
            ).scalar_one()

        # Two whole queries rather than one with the ordering pasted in. The
        # value would have been safe -- it is one of two literals -- but a
        # query built by concatenation is a shape worth not having in a file
        # that also handles paths from the network.
        rows = conn.execute(
            text(_PHOTOS_AT_RANDOM if shuffle else _PHOTOS_IN_ORDER),
            {"sid": str(source_id), "rel": rel, "lim": LIMIT, "off": offset},
        ).all()

    # A subfolder can be closed while its parent is open, and a slideshow must
    # not be the way round that. Checked per folder rather than per photograph:
    # the rules are about folders, and a year of holidays is one question asked
    # a hundred thousand times otherwise.
    allowed: dict[str, bool] = {}
    items: list[str] = []
    for item_id, dir_path, _filename in rows:
        if dir_path not in allowed:
            folder = f"{prefix}/{dir_path}".rstrip("/") if dir_path else prefix
            allowed[dir_path] = can_read(folder, rules)
        if allowed[dir_path]:
            items.append(str(item_id))

    return {
        "under": path,
        "item_ids": items,
        "count": len(items),
        # What is actually there, so the interface can say "10,000 of 100,000"
        # rather than quietly presenting a slice as the whole thing. Absent when
        # counting was skipped, which an endless slideshow does — it is never
        # going to reach the end, so the size of the folder tells it nothing.
        "total": total,
        "truncated": total is not None and total > len(items),
        "shuffled": shuffle,
        "offset": offset,
    }


@router.get("/search")
async def search(
    q: str = Query(min_length=1, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    under: str | None = Query(
        None, description="Restrict to this folder and everything below it"
    ),
    user: CurrentUser = Depends(require_user),
) -> list[dict]:
    """Filename search, typo-tolerant via trigram similarity.

    `under` narrows it to one folder and its descendants. Searching the whole
    library is the right default — you usually do not know where a thing is —
    but once you are standing in a folder of a thousand tracks, "everywhere" is the
    wrong answer to "which of these is the live one".

    Semantic search over content arrives in phase 6; this is the literal-filename
    search that Plex never gave us.
    """
    # The mount prefix is part of the browsing path but not of dir_path, so a
    # prefix match has to be built from both halves the same way a listing is.
    scope_prefix = (under or "").rstrip("/")
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT r.filename, r.dir_path, s.mount_prefix, r.available,
                       i.id, i.kind::text, i.size_bytes,
                       -- word_similarity scores the best-matching *substring*, so a
                       -- typo'd query still ranks against a long filename. Plain
                       -- similarity() compares whole strings and misses these.
                       greatest(
                           word_similarity(:q, r.filename),
                           word_similarity(:q, r.dir_path)
                       ) AS score,
                       (r.filename ILIKE '%' || :q || '%') AS name_hit
                FROM replicas r
                JOIN items i   ON i.id = r.item_id
                JOIN sources s ON s.id = r.source_id
                -- Folder names are searchable too: "wall" should find the contents of
                -- "Pink Floyd/The Wall" even though no filename contains it (§2).
                WHERE (
                       r.filename ILIKE '%' || :q || '%'
                    OR r.dir_path ILIKE '%' || :q || '%'
                    -- 0.3 measured against this corpus: genuine typos score 0.33-0.71
                    -- ("trck"->track2 = 0.40, "beech"->beach = 0.33), unrelated pairs
                    -- top out at 0.20. Retune if the corpus character changes.
                    OR word_similarity(:q, r.filename) > 0.3
                    OR word_similarity(:q, r.dir_path) > 0.3
                  )
                  AND (
                       :under = ''
                    OR s.mount_prefix || CASE WHEN r.dir_path = '' THEN ''
                                              ELSE '/' || r.dir_path END = :under
                    OR s.mount_prefix || CASE WHEN r.dir_path = '' THEN ''
                                              ELSE '/' || r.dir_path END
                       LIKE :under || '/%'
                  )
                ORDER BY name_hit DESC, score DESC, r.filename COLLATE natsort
                LIMIT :lim
                """
            ),
            {"q": q, "lim": limit, "under": scope_prefix},
        ).all()

        playable = playable_now(conn, [r[4] for r in rows])

    # Filtered after the query rather than inside it: a result someone cannot
    # open must not appear, or search becomes a way to learn what exists.
    rules = library_scope(user.id)
    return [
        {
            "item_id": str(r[4]),
            "filename": r[0],
            "path": f"{r[2]}/{r[1]}".rstrip("/"),
            "kind": r[5],
            "size": r[6],
            "available": str(r[4]) in playable,
        }
        for r in rows
        if can_read(f"{r[2]}/{r[1]}".rstrip("/"), rules)
    ]


@router.post("/sources/{source_id}/scan", status_code=status.HTTP_202_ACCEPTED)
async def trigger_scan(
    source_id: UUID,
    background: BackgroundTasks,
    user: CurrentUser = Depends(require_user),
) -> dict:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin only")

    with get_engine().connect() as conn:
        row = conn.execute(
            text("SELECT id, config_encrypted FROM sources WHERE id = :id"),
            {"id": str(source_id)},
        ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such source")

    if is_scanning(source_id):
        return {"started": False, "source_id": str(source_id)}

    connector = connector_for(source_id)
    if connector is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "source has no configured root")

    background.add_task(_scan_then_extract, source_id, connector)
    return {"started": True, "source_id": str(source_id)}


def _scan_then_extract(source_id: UUID, connector) -> None:
    """Index first, read tags second.

    Scanning only touches directory entries, so the folder view is usable almost
    immediately. Reading tags opens every file, which is far slower — running it
    after means a large library is browsable long before it is fully described.
    """
    if scan_source(source_id, connector).skipped:
        return
    # Folders may have moved during a scan, so anything remembered about where
    # things are is now a guess.
    forget_connectors()

    # Tag extraction reads bytes, which over a network is slow — hence the two
    # passes. It is no longer skipped for remote sources, though: doing so left
    # nine thousand Drive files with no artist, album or title at all, which is
    # most of the library. Only the tag header is fetched, so the cost is
    # kilobytes per file rather than the file.
    extract_for_source(source_id, connector)

    # Lengths for anything catalogued before they could be derived. Converges:
    # only rows still missing one are read, so each pass has less to do than the
    # last and an interrupted one loses nothing -- every length is written as it
    # is worked out.
    #
    # Bounded per pass, which matters more since this began covering video as
    # well as audio. The host is a mini PC with 16 GB, and reading thousands of
    # files in one unbroken run is how two jobs on this machine were killed for
    # memory. A few thousand a night reaches the end of a library this size
    # within a week and never competes with anything.
    from .metadata import backfill_durations

    backfill_durations(source_id, connector, limit=2000)


# Connectors are kept rather than rebuilt. A Drive connector remembers which
# folder ids it has already resolved, and that memory is the difference between
# a one-second read and a seven-second one: built fresh, it has to walk from the
# root of the drive, listing every folder on the way, before it can ask for a
# single byte. A browser makes several range requests to play one song.
_connectors: dict[UUID, object] = {}


def forget_connectors() -> None:
    """Drop the cache — after a scan, when the tree may have changed."""
    _connectors.clear()
    # What was known about each source went with them: a folder that has just
    # been granted, removed, or switched off must not be answered from memory.
    _reach.clear()


def connector_for(source_id: UUID):
    """The connector for a source, reused if one has already been built."""
    existing = _connectors.get(source_id)
    if existing is not None:
        return existing

    built = _build_connector(source_id)
    if built is not None:
        _connectors[source_id] = built
    return built


def _build_connector(source_id: UUID):
    """Build the right connector for a source, whatever kind it is."""
    from pathlib import Path

    from .sources.gdrive import GoogleDriveConnector

    with get_engine().connect() as conn:
        row = conn.execute(
            text("SELECT kind::text, mount_prefix, remote_id FROM sources WHERE id = :id"),
            {"id": str(source_id)},
        ).first()
    if row is None:
        return None

    kind, prefix, remote_id = row
    if kind == "gdrive":
        if not remote_id:
            return None
        return GoogleDriveConnector(remote_id, Path(get_settings().gdrive_key_file))

    root = _root_for_source(source_id)
    return LocalConnector(root) if root else None


def _root_for_source(source_id: UUID) -> str | None:
    """Resolve a source's on-disk root from configuration.

    Roots come from the environment rather than the database for now: they are
    deployment facts, and keeping them out of the DB avoids a stored path that
    silently stops matching the container's mounts.
    """
    settings = get_settings()
    with get_engine().connect() as conn:
        prefix = conn.execute(
            text("SELECT mount_prefix FROM sources WHERE id = :id"), {"id": str(source_id)}
        ).scalar_one_or_none()

    for name, root in settings.parsed_media_roots:
        if f"/local/{name.lower()}" == prefix:
            return root

    # Added through the interface rather than the environment. The path the
    # server can reach it by is stored with the source, because for a folder on
    # this machine the path *is* the provider's handle for it.
    with get_engine().connect() as conn:
        stored = conn.execute(
            text("SELECT remote_id FROM sources WHERE id = :id AND kind = 'local'"),
            {"id": str(source_id)},
        ).scalar_one_or_none()
    return stored or None
