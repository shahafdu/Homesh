"""Read-only keys: a program on the PC reading one folder as an ordinary account.

The owner wanted Claude on the PC to look at the files of one chosen folder and
never to change anything. A person signs in with a passkey; a program cannot, and
the alternative -- an AI driving a signed-in browser -- acts with the owner's
full rights. So a key signs a program in as an ordinary account, made in People
and given only that folder, and the access code already confines everything that
account reads (docs/design/09-ai-reader.md).

Three things keep a key to reading, each on its own:

- **Only an ordinary account.** A key is refused for an administrator or the
  owner when it is made, and again on every use, so a key whose account is later
  promoted stops working rather than quietly gaining the new rights.
- **Only GET, only on a short list.** `gate` refuses anything else before the
  route runs, so a route added tomorrow is closed to keys until someone adds it
  to `ALLOWED` deliberately. `test_apikeys.py` walks every route to hold that.
- **No route makes or revokes one.** That is done inside the api container,
  `python -m app.apikeys create --account <handle> --name <label>`, by whoever
  already controls the server; `tools/reader-key.ps1` wraps it.

The key itself is shown once and never stored: only its SHA-256, as for
sessions, so a database dump or a backup yields nothing usable.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import secrets
import sys
from datetime import timedelta
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import Connection
from starlette.concurrency import run_in_threadpool

from . import throttle, webguard
from .db import get_engine
from .security import CurrentUser, audit

log = logging.getLogger("homesh.apikeys")

PREFIX = "hk_"

# Ten a minute on average, with room for a burst: listing a folder and opening
# a handful of its files is a few dozen requests, and a program in a loop is
# stopped long before it is a load on the PC.
KEY_USE = throttle.Limit(600, timedelta(minutes=10))

_ID = r"[^/]+"

# What a key may ask for. Anchored, so that nothing beneath one of these paths
# rides along on it. Every one is a read that already applies the account's
# library scope.
ALLOWED = tuple(
    re.compile(p)
    for p in (
        r"^/api/health$",
        r"^/api/sources$",
        r"^/api/browse$",
        r"^/api/search$",
        rf"^/api/items/{_ID}/url$",
        rf"^/api/thumb/{_ID}$",
        rf"^/api/stream/{_ID}$",
        rf"^/api/documents/{_ID}$",
    )
)

# The ones that hand over a file's contents, recorded so the owner can see
# afterwards what was looked at.
_OPENED = re.compile(r"^/api/(?:stream|thumb|documents)/([^/]+)$")


class KeyRefused(Exception):
    """A key cannot be made for this account. The message says why."""


def _hash(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def allowed(method: str, path: str) -> bool:
    return method.upper() == "GET" and any(p.match(path) for p in ALLOWED)


def presented(request: Request) -> str | None:
    """The key in `Authorization: Bearer hk_...`, if one was sent.

    Any other bearer value is not a key and is left alone: nothing else here
    reads that header, so it changes nothing either way.
    """
    header = request.headers.get("authorization") or ""
    scheme, _, value = header.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value.startswith(PREFIX):
        return None
    return value


def create(conn: Connection, handle: str, name: str,
           created_by: UUID | None = None) -> tuple[UUID, str]:
    """Make a key for an ordinary account. Returns (id, key); the key is not kept."""
    name = (name or "").strip()
    if not name:
        raise KeyRefused("give the key a name, so it can be told apart later")
    row = conn.execute(
        text("SELECT id, is_admin, is_owner FROM users WHERE handle = :h"),
        {"h": handle},
    ).first()
    if row is None:
        raise KeyRefused(f"there is no account called {handle!r}")
    if row.is_admin or row.is_owner:
        raise KeyRefused(
            "keys are only for ordinary accounts: make an account in People, "
            "give it the one folder, and make the key for that account"
        )
    key = PREFIX + secrets.token_urlsafe(32)
    key_id = conn.execute(
        text(
            """
            INSERT INTO api_keys (user_id, name, key_hash, created_by)
            VALUES (:u, :n, :h, :by) RETURNING id
            """
        ),
        {"u": str(row.id), "n": name, "h": _hash(key),
         "by": str(created_by) if created_by else None},
    ).scalar_one()
    audit(conn, "apikey.created", row.id, {"key": str(key_id), "name": name}, None)
    return key_id, key


def list_keys(conn: Connection) -> list[dict]:
    rows = conn.execute(
        text(
            """
            SELECT k.id, u.handle, k.name, k.created_at, k.last_used_at, k.revoked_at
            FROM api_keys k JOIN users u ON u.id = k.user_id
            ORDER BY k.created_at
            """
        )
    ).all()
    return [
        {"id": r.id, "account": r.handle, "name": r.name, "created_at": r.created_at,
         "last_used_at": r.last_used_at, "revoked_at": r.revoked_at}
        for r in rows
    ]


def revoke(conn: Connection, key_id: UUID) -> bool:
    """Stop a key working. False when there is no such key still in use."""
    row = conn.execute(
        text(
            """
            UPDATE api_keys SET revoked_at = now()
            WHERE id = :id AND revoked_at IS NULL
            RETURNING user_id
            """
        ),
        {"id": str(key_id)},
    ).first()
    if row is None:
        return False
    audit(conn, "apikey.revoked", row.user_id, {"key": str(key_id)}, None)
    return True


def lookup(key: str) -> tuple[CurrentUser, UUID] | None:
    """Who a key signs in as, or None when it is unknown, revoked, or its
    account is now an administrator or the owner."""
    with get_engine().begin() as conn:
        row = conn.execute(
            text(
                """
                SELECT u.id, u.handle, u.display_name, k.id AS key_id
                FROM api_keys k JOIN users u ON u.id = k.user_id
                WHERE k.key_hash = :h
                  AND k.revoked_at IS NULL
                  AND NOT u.is_admin
                  AND NOT u.is_owner
                """
            ),
            {"h": _hash(key)},
        ).first()
        if row is None:
            return None
        # At most once a minute: a folder of thumbnails is dozens of requests,
        # and a row rewritten for each would be the cost, not the record.
        conn.execute(
            text(
                """
                UPDATE api_keys SET last_used_at = now()
                WHERE id = :id
                  AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')
                """
            ),
            {"id": str(row.key_id)},
        )
    user = CurrentUser(id=row.id, handle=row.handle, display_name=row.display_name,
                       is_admin=False)
    return user, row.key_id


def _record_read(user_id: UUID, key_id: UUID, item: str, ip: str | None) -> None:
    with get_engine().begin() as conn:
        audit(conn, "apikey.read", user_id, {"item": item, "key": str(key_id)}, ip)


def _refuse(code: int, detail: str, headers: dict | None = None) -> JSONResponse:
    return webguard.add_security_headers(
        JSONResponse({"detail": detail}, status_code=code, headers=headers)
    )


async def gate(request: Request, call_next):
    """Refuse a key anywhere it was not meant for; sign it in where it was.

    Runs before every route. A request without a key passes untouched.
    """
    key = presented(request)
    if key is None:
        return await call_next(request)

    # Before the key is even looked up: what is not on the list is refused the
    # same whether the key is good, so a key cannot be probed against a write.
    if not allowed(request.method, request.url.path):
        return _refuse(403, "a reading key can only read")

    try:
        found = await run_in_threadpool(lookup, key)
        if found is None:
            # A wrong key is a guess at a credential, so it is counted where
            # wrong sign-ins are.
            throttle.hit("sign-in", throttle.caller(request), throttle.SIGN_IN)
            return _refuse(401, "this key does not work: it is unknown, revoked, "
                                "or its account is no longer an ordinary one")
        user, key_id = found
        throttle.hit("apikey", str(key_id), KEY_USE)
    except HTTPException as exc:
        return _refuse(exc.status_code, str(exc.detail), exc.headers)

    request.state.key_user = user
    response = await call_next(request)

    opened = _OPENED.match(request.url.path)
    if opened and response.status_code < 400:
        try:
            await run_in_threadpool(
                _record_read, user.id, key_id, opened.group(1),
                request.client.host if request.client else None,
            )
        except Exception:  # noqa: BLE001 - a read is never lost to its record
            log.exception("could not record a read by a key")
    return response


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.apikeys",
        description="Make, list and revoke read-only keys. Run inside the api container.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    made = sub.add_parser("create", help="make a key for an ordinary account")
    made.add_argument("--account", required=True, help="the account's handle")
    made.add_argument("--name", required=True, help="a label, e.g. 'Claude on the PC'")
    sub.add_parser("list", help="every key, and whether it still works")
    gone = sub.add_parser("revoke", help="stop a key working")
    gone.add_argument("id", type=UUID)
    args = parser.parse_args(argv)

    from .db import run_migrations

    run_migrations()
    if args.command == "create":
        try:
            with get_engine().begin() as conn:
                key_id, key = create(conn, args.account, args.name)
        except KeyRefused as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return 1
        # The key on stdout alone, so a script can capture it; everything a
        # person reads goes to stderr.
        print(f"Made key {key_id} for {args.account}. It is shown this once.",
              file=sys.stderr)
        print(key)
        return 0
    if args.command == "list":
        with get_engine().connect() as conn:
            keys = list_keys(conn)
        if not keys:
            print("No keys.")
        for k in keys:
            state = f"revoked {k['revoked_at']:%Y-%m-%d}" if k["revoked_at"] else "works"
            used = f"{k['last_used_at']:%Y-%m-%d %H:%M}" if k["last_used_at"] else "never"
            print(f"{k['id']}  {k['account']:<16} {k['name']:<24} last used {used:<16} {state}")
        return 0
    with get_engine().begin() as conn:
        done = revoke(conn, args.id)
    print("Revoked." if done else "No such key, or it was already revoked.")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
