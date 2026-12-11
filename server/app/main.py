"""Homesh core API.

Phase 0: the stack stands up, the schema applies, health is observable.
Auth, sources and the control tower land in the phases that follow.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from . import aihistory, alerts, apikeys, lanaddr, webguard
from .ai_api import router as ai_router
from .assistant_api import router as assistant_router
from .auth import ensure_bootstrap_code
from .auth import router as auth_router
from .backups import router as backups_router
from .config import get_settings
from .db import check_connection, run_migrations
from .discovery import serve as serve_discovery
from .documents import router as documents_router
from .library import register_sources
from .library import router as library_router
from .notify_api import knows_phone
from .notify_api import router as notify_router
from .occupancy import refresh_loop as watch_receiver
from .people import router as people_router
from .playlists import router as playlists_router
from .prefs import router as prefs_router
from .renderers import router as renderers_router
from .security import SESSION_COOKIE
from .security import _lookup as _lookup_session
from .sendcopy import router as sendcopy_router
from .sendcopy import sweep_forever as sweep_send_copies
from .sharing import router as sharing_router
from .stream import router as stream_router
from .transcode import router as transcode_router
from .upkeep import run_forever as scan_forever
from .zones import router as zones_router

settings = get_settings()
logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
log = logging.getLogger("homesh")


class _SuppressHealthProbes(logging.Filter):
    """Drop successful health-check access lines.

    Compose probes /api/health every 10s. Left alone it buries everything else;
    failures still get through, which is the part worth seeing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            path, status = args[2], args[4]
            if path == "/api/health" and status == 200:
                return False
        return True


logging.getLogger("uvicorn.access").addFilter(_SuppressHealthProbes())
logging.getLogger("uvicorn.access").addFilter(webguard.RedactQueries())


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Homesh starting — origin=%s rp_id=%s", settings.public_origin, settings.rp_id)

    if not settings.is_configured:
        # Loud, but not fatal: the operator gets a clear health response rather
        # than a container that crash-loops with a stack trace.
        log.error(
            "MASTER_KEY and/or SECRET_KEY are unset. Generate them with:\n"
            '  python -c "import secrets,base64;'
            'print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"'
        )
    else:
        applied = run_migrations()
        if applied:
            log.info("applied migrations: %s", ", ".join(applied))
        else:
            log.info("schema up to date")

        # A question being answered when the server stopped has nothing working
        # on it now.
        aihistory.close_stale()

        # Nor is a scan: this process runs them all.
        from .scanner import close_interrupted

        if released := close_interrupted():
            log.info("%d scan(s) cut off by the restart will run again", released)

        # The standby's accounts and sources come from the PC's backups. Letting
        # it register folders of its own would write rows the next restore
        # replaces, and a first-run code there would let whoever reached it
        # first make an owner account on a machine that is not the house.
        from .standby import is_standby

        if not is_standby():
            register_sources()

        code = None if is_standby() else ensure_bootstrap_code()
        if code:
            log.warning(
                "\n"
                "  ┌──────────────────────────────────────────────┐\n"
                "  │  No users yet. First-run bootstrap code:      │\n"
                "  │                                              │\n"
                "  │      %-8s                                │\n"
                "  │                                              │\n"
                "  │  Open %-38s│\n"
                "  │  and register a passkey with this code.      │\n"
                "  └──────────────────────────────────────────────┘",
                code,
                settings.public_origin,
            )

    # Keeps the catalog current on its own. Held so shutdown can cancel it
    # rather than leaving a scan writing into a closing connection pool.
    upkeep = asyncio.create_task(scan_forever())

    # Scans a folder the PC's watcher reported as changed, after it settles.
    from .upkeep import requested_scans_forever

    requested = asyncio.create_task(requested_scans_forever())

    # Drive says what changed, so most changes there appear within a quarter hour.
    from .upkeep import drive_changes_forever

    drive_changes = asyncio.create_task(drive_changes_forever())

    # The traffic with the other machine, through the bucket: on the PC,
    # carrying out changes made on the standby; on the standby, sending them
    # and taking the PC's newest backup.
    from .upkeep import sync_forever

    syncing = asyncio.create_task(sync_forever())

    # The notification mailbox: "backups have stopped", and expired messages
    # thrown away.
    from .upkeep import mailbox_forever

    mailbox = asyncio.create_task(mailbox_forever())

    # Throws away converted copies whose download never finished.
    send_copies = asyncio.create_task(sweep_send_copies())

    # Answers "where is the server?" on the LAN, so a television never has to be
    # told an address with a remote control.
    finder = asyncio.create_task(serve_discovery())

    # Keeps the receiver's state current so the control tower can answer from
    # memory instead of waiting on the hardware.
    watcher = asyncio.create_task(watch_receiver())

    # Notices when the configured LAN address stops answering — a DHCP lease
    # moving is the ordinary case — so the address handed to screens can fall
    # back to one that devices are demonstrably reaching us at.
    address = asyncio.create_task(lanaddr.watch())

    yield

    for task in (upkeep, finder, watcher, address, syncing, mailbox, requested, drive_changes,
                 send_copies):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    log.info("Homesh stopped")


def build_stamp() -> str:
    """Which code is running: "2026.09.19-85df90c", the commit's date and id.

    Stamped into the image when it is built. This said "0.1.0" for a month
    whatever it was running -- a number written on the first day and never
    changed, which cannot tell one build from another or the PC from the
    standby. "dev" where nothing stamped it: a test run, or a build by hand.
    """
    return os.environ.get("HOMESH_BUILD", "").strip() or "dev"


app = FastAPI(
    title="Homesh",
    version=build_stamp(),
    lifespan=lifespan,
    # Off wherever Homesh is really deployed. A list of every endpoint and its
    # parameters is a map for whoever can reach the server, and the household
    # has no use for it; a developer on localhost still gets it.
    docs_url=None if settings.secure_cookies else "/api/docs",
    openapi_url=None if settings.secure_cookies else "/api/openapi.json",
    redoc_url=None,
)

# The web client is same-origin in production; this only opens the dev server.
if not settings.secure_cookies:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# What a write may do on the standby: be kept and carried back, be handled
# there, or be refused. Inert on the PC.
from .standby import StandbyGate  # noqa: E402

app.add_middleware(StandbyGate)

app.include_router(ai_router)
app.include_router(assistant_router)
app.include_router(auth_router)
app.include_router(backups_router)
app.include_router(documents_router)
app.include_router(library_router)
app.include_router(notify_router)
app.include_router(people_router)
app.include_router(playlists_router)
app.include_router(prefs_router)
app.include_router(sendcopy_router)
app.include_router(sharing_router)
app.include_router(renderers_router)
app.include_router(stream_router)
app.include_router(transcode_router)
app.include_router(zones_router)


# The development server is another origin by design; nothing else is.
_DEV_ORIGINS = () if settings.secure_cookies else ("http://localhost:5173",)


@app.middleware("http")
async def browser_guards(request, call_next):
    """Refuse writes from other pages; tell the browser how to treat ours."""
    if webguard.write_is_from_elsewhere(request, _DEV_ORIGINS):
        log.warning("refused a %s to %s from %s", request.method, request.url.path,
                    request.headers.get("origin"))
        return webguard.add_security_headers(webguard.refuse_cross_origin())
    return webguard.add_security_headers(await call_next(request))


@app.middleware("http")
async def watch_changes(request, call_next):
    """Count what other people change, so an administrator hears of it once.

    Looks only at successful writes to the paths in `alerts.WATCHED`. A change
    replayed from the standby was already counted where it was made.
    """
    response = await call_next(request)
    try:
        if 200 <= response.status_code < 300:
            kind = alerts.watched_kind(request.method, request.url.path)
            if kind and not getattr(request.state, "from_standby", False):
                actor = getattr(request.state, "replay_user", None)
                if actor is None:
                    token = request.cookies.get(SESSION_COOKIE)
                    actor = _lookup_session(token) if token else None
                if actor is not None:
                    alerts.record_change(
                        actor.id, kind,
                        via_assistant=bool(getattr(request.state, "via_assistant", False)),
                    )
    except Exception:  # noqa: BLE001 - a response is never lost to the watcher
        log.exception("could not watch a change")
    return response


@app.middleware("http")
async def learn_our_address(request, call_next):
    """Notice how devices in the house reach us.

    A DHCP lease moves and LAN_BASE_URL is silently wrong; anything arriving at
    a private address is evidence of one that works. Cheap: a header read.
    """
    lanaddr.note_host(request.headers.get("host"))
    return await call_next(request)


# Declared last, so it runs first: a read-only key is refused anywhere off its
# list before any other middleware or route sees the request.
app.middleware("http")(apikeys.gate)


@app.get("/api/health")
async def health() -> JSONResponse:
    db_ok = check_connection()
    configured = settings.is_configured

    problems = []
    if not configured:
        problems.append("MASTER_KEY/SECRET_KEY not set")
    if not db_ok:
        problems.append("database unreachable")

    from .standby import role

    body = {
        # Which machine answered. The interface shows a banner when it is the
        # standby, so a refused change is explained before it is attempted.
        "role": role(),
        "status": "ok" if not problems else "degraded",
        "version": app.version,
        "database": "ok" if db_ok else "unreachable",
        "configured": configured,
        "problems": problems,
    }
    # 200 even when degraded: the endpoint is for humans and Compose alike, and
    # a running-but-misconfigured service is a different thing from a dead one.
    return JSONResponse(body)


# ── The TV app ──────────────────────────────────────────────────────────────
# A set-top box has no easy way to receive a file. It has a network connection to
# this server and a remote control, so the server hands out the APK itself and
# the box fetches it with a URL short enough to type on a D-pad.
#
# Unauthenticated, deliberately: the box has no account and no keyboard worth the
# name, and the payload is the same open-source APK published in the repository.
# It carries no secret, names no address, and grants nothing — installing it
# still requires pairing from a signed-in phone before the screen can play
# anything.

def _tv_apk_path() -> Path:
    """Resolved per request, not at import.

    The APK is built outside the container and appears in a mounted directory.
    Reading it once at startup would mean a server that had to be restarted
    before it would hand out a build made a minute after it booted.
    """
    return Path(os.environ.get("TV_APK_PATH", "/app/tv-app/homesh-tv.apk"))


@app.get("/tv.json", include_in_schema=False)
async def tv_version() -> Response:
    """What build the server is offering.

    The app reads this on launch and updates itself. Unauthenticated for the same
    reason the APK is: a television has no account, and a version number is not a
    secret.
    """
    info = _tv_apk_path().with_name("homesh-tv.json")
    if not info.is_file():
        return JSONResponse({"detail": "no TV app build present"}, status_code=404)
    return FileResponse(info, media_type="application/json")


@app.get("/tv.address", include_in_schema=False)
def tv_address(request: Request) -> Response:
    """Where a television can reach this server.

    Not `window.location.origin`, which is whatever the phone in your hand is
    using. On a tailnet that is a ts.net name, and a set-top box is not on the
    tailnet — so the address shown for the app was one the television could not
    resolve at all, which is exactly the ERR_NAME_NOT_RESOLVED it reported.

    A television is on the house network, so it needs the house address. That is
    configuration, never written down here.

    The house address is all an unknown caller gets: a television needs it
    before it is paired, and anything that can ask already reached the PC by
    it. The rest -- the outside address, the standby, the apps beside Homesh
    and the address that wakes the PC -- is the household's own configuration,
    so it goes only to someone known: a signed-in session, or a phone's
    notification token. The token is what the phone app really has: Homesh is
    signed into in the browser's tab, whose cookies the app cannot read.
    """
    lan = lanaddr.lan_base() or ""
    configured = (get_settings().lan_base_url or "").strip().rstrip("/")
    from .standby import role

    standby_at = (get_settings().standby_origin or "").strip().rstrip("/")
    token = request.cookies.get(SESSION_COOKIE)
    known = (bool(token) and _lookup_session(token) is not None) or knows_phone(request)
    wake_mac = get_settings().wake_mac
    private = {
        # Where to go when the PC does not answer. Only the primary says.
        "standby": (standby_at or None) if role() == "primary" else None,
        # Other apps to offer beside Homesh. Only the primary says, for the
        # same reason: the phone learns its configuration from the PC.
        "apps": phone_apps(get_settings().phone_apps) if role() == "primary" else [],
        # The address that works from outside the house, which is a
        # different question from the house address and the one a phone away
        # from home needs answered.
        "origin": get_settings().public_origin.rstrip("/") or None,
        # What a phone on the house network sends a wake-on-LAN packet to.
        # Left out when unset, and only the PC is ever given the setting.
        # Only the primary says, like the standby and the apps: a WAKE_MAC
        # copied to the standby's environment by mistake stays unsaid there.
        **({"wake": {"mac": wake_mac}} if wake_mac and role() == "primary" else {}),
    }
    # Left out, not emptied, for a caller nobody knows: a phone app that
    # replaces its list with whatever arrives would otherwise lose the apps it
    # learned while signed in.
    return JSONResponse(
        {
            **(private if known else {}),
            # Which machine answered. The phone app learns addresses only from
            # the primary: taken from the standby, "origin" would be the
            # standby's own, and the phone would go on opening Oracle long after
            # the PC was back.
            "role": role(),
            "lan": lan or None,
            # Said out loud when the two differ, because the difference is the
            # bug being reported: an address that was right when it was written
            # down and is not any more.
            "stale_config": bool(configured and lan and configured != lan),
            "short": _short_address(lan),
            # Worth distinguishing: no LAN address configured is a different
            # problem from a television that cannot reach one.
            "detail": None
            if lan
            else "No house-network address known yet. Set LAN_BASE_URL, or open "
            "Homesh once from a device on your home network.",
        }
    )


def phone_apps(configured: str) -> list[dict[str, str | bool | None]]:
    """Parse PHONE_APPS into buttons, dropping what is not a web address.

    Each entry is `Name|address on the PC|address on the standby|same`, the
    last two optional: the phone opens the PC's copy when it answers and the
    standby's when it does not, the same order it follows for Homesh itself.

    `same` says the two copies are interchangeable -- the same data, no
    sign-in of their own, nothing that answers differently on the standby --
    so the phone may send each request to whichever answers, under one
    address, and never reload the page to change machines. Only the app's
    owner knows that, so it is declared here rather than guessed.

    A malformed entry is skipped rather than refused: it is a line somebody
    typed into .env by hand, and one typo should not take the others, or the
    address endpoint the phone depends on, down with it. A malformed standby
    address costs only the fallback, not the button.
    """
    web = ("https://", "http://")
    apps: list[dict[str, str | bool | None]] = []
    for entry in configured.split(";"):
        name, url, standby, same, *_ = [*(part.strip() for part in entry.split("|")), "", "", ""]
        if name and url.startswith(web):
            fallback = standby if standby.startswith(web) else None
            app: dict[str, str | bool | None] = {"name": name, "url": url, "standby": fallback}
            if fallback and same.lower() == "same":
                app["same"] = True
            apps.append(app)
    return apps


# Entries of NOTIFY_SENDERS already reported as skipped, by position, so a
# typo is one line in the log rather than one per message.
_senders_reported: set[tuple[int, str]] = set()

# Shorter than this and a key is guessable in a way the rate limit alone does
# not make up for. secrets.token_urlsafe(32) gives 43.
MIN_SENDER_KEY = 32


def notify_senders(configured: str, apps: list[dict]) -> dict[str, str]:
    """name -> key. An entry is kept only if its key is at least 32 characters
    and its name is an app in PHONE_APPS. Anything else is skipped and logged
    once, by position ("entry 2"), never by content.

    The name must be an app the phone knows, because a message's path is
    opened inside the app of that name: a sender with no app has nowhere to
    send anyone. "Homesh" is the server's own and cannot be configured, so no
    key can post as Homesh. A key given twice is dropped the second time,
    since it could no longer say which app is posting.
    """
    from .notify import HOMESH

    known = {str(app["name"]) for app in apps}
    out: dict[str, str] = {}
    for position, entry in enumerate(configured.split(";"), start=1):
        if not entry.strip():
            continue
        name, _, key = (part.strip() for part in entry.partition("|"))
        if name.casefold() == HOMESH.casefold():
            why = "the name is reserved for Homesh itself"
        elif name not in known:
            why = "the name is not one of PHONE_APPS"
        elif len(key) < MIN_SENDER_KEY:
            why = f"the key is shorter than {MIN_SENDER_KEY} characters"
        elif name in out or key in out.values():
            why = "the name or the key is given twice"
        else:
            out[name] = key
            continue
        if (position, why) not in _senders_reported:
            _senders_reported.add((position, why))
            log.warning("NOTIFY_SENDERS entry %d skipped: %s", position, why)
    return out


# Successes are kept; a failure is retried after a few minutes. Kept for good,
# a failure meant that a port 80 which was not answering the first time anyone
# opened the pairing panel was never offered again until a restart.
_SHORT_RETRY = 300.0
_short_cache: dict[str, tuple[str | None, float]] = {}


def _short_address(lan: str) -> str | None:
    hit = _short_cache.get(lan)
    if hit is not None and (hit[0] is not None or time.monotonic() - hit[1] < _SHORT_RETRY):
        return hit[0]
    found = _probe_short_address(lan)
    _short_cache[lan] = (found, time.monotonic())
    return found


def _probe_short_address(lan: str) -> str | None:
    """The same server without the port, when port 80 really does answer.

    Deliberately a plain `def`, called from a plain `def` endpoint so FastAPI
    runs the pair in its threadpool. The probe travels out to the host and back
    into this very server, so on the event loop it would be waiting for a reply
    that only the event loop can send — a request that times out against
    itself. That is not hypothetical: written as `async def` this returned null
    every time, while the identical probe from a shell returned 200 in 0.18s.

    Cached by the caller, because the answer is a property of the deployment
    and this is asked every time somebody opens the pairing panel.
    """
    if not lan.endswith(":8080"):
        return None
    bare = lan[: -len(":8080")]
    try:
        with httpx.Client(timeout=1.5) as probe:
            if probe.get(f"{bare}/api/health").status_code == 200:
                return bare
    except httpx.HTTPError:
        pass
    return None


@app.get("/phone.json", include_in_schema=False)
async def phone_version() -> Response:
    """What phone app build the server is offering.

    The phone app compares this with its own version when asked to check for
    updates. Unauthenticated like the television's: it is asked before anybody
    has signed in, and a version number is not a secret.
    """
    info = _tv_apk_path().with_name("homesh-phone.json")
    if not info.is_file():
        return JSONResponse({"detail": "no phone app build present"}, status_code=404)
    return FileResponse(
        info, media_type="application/json", headers={"Cache-Control": "no-store"}
    )


@app.get("/phone", include_in_schema=False)
async def phone_apk() -> Response:
    """The phone app: a way in when the way in is down.

    Not the interface — the browser is, and that is where the passkey works.
    This exists for the one thing a web page cannot do for itself: when Android
    has stopped Tailscale and the server cannot be reached, open Tailscale.
    """
    apk = _tv_apk_path().with_name("homesh-phone.apk")
    if not apk.is_file():
        return JSONResponse(
            {"detail": "No phone app build present. Run APP=phone tools/build-tv-apk.sh."},
            status_code=404,
        )

    version = "unknown"
    info = apk.with_name("homesh-phone.json")
    if info.is_file():
        with suppress(Exception):
            version = json.loads(info.read_text()).get("versionName", "unknown")

    return FileResponse(
        apk,
        media_type="application/vnd.android.package-archive",
        filename=f"homesh-phone-{version}.apk",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/apk", include_in_schema=False)
async def tv_apk_short() -> Response:
    """The same download, at an address short enough to type on a remote.

    Every character matters here: this is typed with a d-pad on an on-screen
    keyboard, and a browser handed something long and unfamiliar offers to
    search for it instead — which is what produced a Google results page where
    the app should have been.

    **Not `/tv`.** That is the TV interface itself, which is what the installed
    app loads on every launch. Putting the download there pointed every screen
    in the house at an APK instead of a page: black screen, no request the
    server could even log as wrong. The two are one character apart and could
    not be more different.
    """
    return RedirectResponse("/tv.apk", status_code=307)


@app.get("/tv.apk", include_in_schema=False)
async def tv_apk() -> Response:
    apk = _tv_apk_path()
    if not apk.is_file():
        return JSONResponse(
            {
                "detail": "No TV app build present. Run tools/build-tv-apk.sh, "
                "or download it from the repository's releases."
            },
            status_code=404,
        )
    # The version is in the filename, and nothing may cache it.
    #
    # Downloader — the tool used to install this on a set-top box — saves to the
    # name the server gives and offers to install whatever is already there
    # under that name. With every build called homesh-tv.apk, a box that had
    # ever downloaded one could quietly reinstall the old file and report
    # success, which is a full day of testing an app that never changed. A name
    # that carries the version cannot be confused with an earlier one.
    version = "unknown"
    info = apk.with_name("homesh-tv.json")
    if info.is_file():
        with suppress(Exception):
            version = json.loads(info.read_text()).get("versionName", "unknown")

    return FileResponse(
        apk,
        media_type="application/vnd.android.package-archive",
        filename=f"homesh-tv-{version}.apk",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


# ── Web client ──────────────────────────────────────────────────────────────
# Mounted last so it never shadows /api. Absent in local dev, where Vite serves
# the client on :5173 and proxies /api here.

_STATIC = Path(__file__).resolve().parent.parent / "static"

# How long the browser may keep each thing.
#
# The page that names the others must always be checked. It carries the
# content-hashed filename of the current build, so a stale copy points a phone
# at an old bundle and the app it shows is however old that copy is — which is
# indistinguishable, from the sofa, from a feature never having been built.
# Without a Cache-Control header browsers apply a heuristic of their own, and on
# a phone that can be hours.
#
# Everything under /assets carries a hash in its name, so it can be kept
# forever: a changed file is a different name and is fetched because it has
# never been seen.
_SHELL_CACHING = {"Cache-Control": "no-cache"}
_ASSET_CACHING = {"Cache-Control": "public, max-age=31536000, immutable"}


def _caching_for(path: str) -> dict[str, str]:
    """Forever for a hashed asset, always revalidate for anything else."""
    return _ASSET_CACHING if path.startswith("assets/") else _SHELL_CACHING


if _STATIC.is_dir():

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> Response:
        """Serve built assets, falling back to index.html for client-side routes."""
        # An unmatched /api/* path is a genuine 404, not a client-side route. Without
        # this the catch-all answers unknown API calls with the HTML shell, turning
        # every typo'd endpoint into a confusing 200.
        if path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)

        candidate = (_STATIC / path).resolve()
        # Reject traversal: the resolved path must stay inside the static root.
        if path and candidate.is_file() and candidate.is_relative_to(_STATIC):
            return FileResponse(candidate, headers=_caching_for(path))

        # The TV is a second interface to the same system, served from the same
        # origin so it shares cookies and the WebSocket host.
        if path == "tv" or path.startswith("tv/"):
            tv = _STATIC / "tv.html"
            if tv.is_file():
                return FileResponse(tv, headers=_SHELL_CACHING)

        return FileResponse(_STATIC / "index.html", headers=_SHELL_CACHING)

else:
    log.warning("no built client at %s — run the web dev server on :5173", _STATIC)
