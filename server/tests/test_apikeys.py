"""Read-only keys: a program reads one folder as an ordinary account, and nothing else.

What must hold (docs/design/09-ai-reader.md): a key sees only what its account
sees; it works for GET on a short list and nowhere else, which a walk of every
route proves; it is never made for, and stops working for, an administrator or
the owner; and what it opened is recorded, while the key itself never is.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from app import apikeys, throttle
from app.main import app
from app.scanner import scan_source
from app.sources.local import LocalConnector
from tests.test_readonly import mutating_routes


@pytest.fixture
def scanned(source, monkeypatch):
    sid, prefix, root = source
    name = prefix.rsplit("/", 1)[-1]
    monkeypatch.setenv("MEDIA_ROOTS", f"{name}={root}")

    from app.config import get_settings

    get_settings.cache_clear()
    scan_source(sid, LocalConnector(root))
    yield sid, prefix, root
    get_settings.cache_clear()


def _account(db, handle, admin=False, owner=False):
    with db.begin() as conn:
        return conn.execute(
            text(
                """
                INSERT INTO users (handle, display_name, is_admin, is_owner)
                VALUES (:h, :h, :a, :o) RETURNING id
                """
            ),
            {"h": handle, "a": admin, "o": owner},
        ).scalar_one()


@pytest.fixture
def reader(db, user, scanned):
    """An ordinary account given only the Music folder, and a key for it."""
    _sid, prefix, _root = scanned
    uid = _account(db, "reader")
    with db.begin() as conn:
        conn.execute(
            text("INSERT INTO user_library_rules (user_id, path_prefix) VALUES (:u, :p)"),
            {"u": str(uid), "p": f"{prefix}/Music"},
        )
        key_id, key = apikeys.create(conn, "reader", "Claude on the PC")
    return uid, key_id, key, prefix


def _bearer(key):
    return {"Authorization": f"Bearer {key}"}


def _item(db, filename):
    with db.connect() as conn:
        return conn.execute(
            text("SELECT item_id FROM replicas WHERE filename = :f"), {"f": filename}
        ).scalar_one()


class TestReading:
    def test_reads_its_folder(self, anon_client, reader):
        _uid, _kid, key, prefix = reader
        r = anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        assert r.status_code == 200
        assert "Pink Floyd" in [d["name"] for d in r.json()["dirs"]]

    def test_sees_nothing_outside_it(self, anon_client, reader):
        _uid, _kid, key, prefix = reader
        r = anon_client.get(f"/api/browse?path={prefix}/Photos/2019/Greece",
                            headers=_bearer(key))
        # Not an empty listing: a folder outside the scope is not confirmed to exist.
        assert r.status_code == 404
        top = anon_client.get(f"/api/browse?path={prefix}", headers=_bearer(key)).json()
        assert [d["name"] for d in top["dirs"]] == ["Music"]
        assert top["files"] == []

        assert anon_client.get("/api/search?q=beach", headers=_bearer(key)).json() == []
        hits = anon_client.get("/api/search?q=track", headers=_bearer(key)).json()
        assert hits and all("/Music" in h["path"] for h in hits)

    def test_cannot_open_a_file_outside_it(self, anon_client, db, reader):
        _uid, _kid, key, _prefix = reader
        photo = _item(db, "real.png")
        assert anon_client.get(f"/api/items/{photo}/url", headers=_bearer(key)).status_code == 404
        assert anon_client.get(f"/api/thumb/{photo}", headers=_bearer(key)).status_code == 404

    def test_opens_a_file_inside_it(self, anon_client, db, reader):
        _uid, _kid, key, _prefix = reader
        track = _item(db, "03 - Tagged Track.wav")
        url = anon_client.get(f"/api/items/{track}/url", headers=_bearer(key)).json()["url"]
        r = anon_client.get(url, headers=_bearer(key))
        assert r.status_code == 200
        assert r.content[:4] == b"RIFF"

    def test_lists_only_its_folders(self, anon_client, db, reader):
        _uid, _kid, key, prefix = reader
        # A second folder open to the whole household, but not granted to the reader.
        elsewhere = f"/local/elsewhere{uuid.uuid4().hex[:6]}"
        with db.begin() as conn:
            conn.execute(
                text("INSERT INTO sources (kind, name, mount_prefix, audience) "
                     "VALUES ('local', 'Elsewhere', :p, 'everyone')"),
                {"p": elsewhere},
            )
        r = anon_client.get("/api/sources", headers=_bearer(key))
        assert r.status_code == 200
        listed = [s["mount_prefix"] for s in r.json()]
        assert prefix in listed
        assert elsewhere not in listed
        assert all(s["scan"]["error"] is None for s in r.json())

    def test_a_bearer_that_is_not_a_key_is_not_a_sign_in(self, anon_client, reader):
        _uid, _kid, _key, prefix = reader
        r = anon_client.get(f"/api/browse?path={prefix}",
                            headers={"Authorization": "Bearer something-else"})
        assert r.status_code == 401


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", lambda m: "x" if ":path" in m.group(0) else str(uuid.uuid4()),
                  path)


def _every_route() -> set[tuple[str, str]]:
    found = set(mutating_routes())
    for path, ops in app.openapi()["paths"].items():
        for method in ops:
            found.add((method.upper(), path))
    for route in app.routes:
        path = getattr(route, "path", None)
        for method in getattr(route, "methods", set()) or set():
            if path is not None:
                found.add((method, path))
    return found


class TestOnlyTheList:
    def test_the_walk_sees_the_routers(self):
        routes = _every_route()
        assert ("GET", "/api/people") in routes
        assert ("POST", "/api/zones/{zone_id}/pause") in routes
        assert len(routes) > 80

    def test_every_other_route_refuses_a_key(self, anon_client, reader):
        """A new route is closed to keys until it is added to ALLOWED on purpose."""
        _uid, _kid, key, _prefix = reader
        let_through = []
        for method, path in sorted(_every_route()):
            url = _concrete(path)
            if apikeys.allowed(method, url):
                continue
            r = anon_client.request(method, url, headers=_bearer(key))
            if r.status_code != 403:
                let_through.append((method, path, r.status_code))
        assert not let_through, let_through

    @pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
    def test_no_method_but_get_on_a_listed_path(self, anon_client, reader, method):
        _uid, _kid, key, _prefix = reader
        r = anon_client.request(method, "/api/browse", headers=_bearer(key))
        assert r.status_code == 403

    def test_a_listed_path_with_more_after_it_is_refused(self, anon_client, reader):
        _uid, _kid, key, _prefix = reader
        r = anon_client.get(f"/api/thumb/{uuid.uuid4()}/more", headers=_bearer(key))
        assert r.status_code == 403

    def test_a_bad_key_off_the_list_is_refused_the_same(self, anon_client):
        """Whether a key is good is not told to a request that could not use it."""
        r = anon_client.post("/api/zones", headers=_bearer("hk_nothing"), json={})
        assert r.status_code == 403


class TestWhoMayHaveOne:
    @pytest.mark.parametrize("admin,owner", [(True, False), (False, True), (True, True)])
    def test_refused_for_an_administrator_or_the_owner(self, db, admin, owner):
        _account(db, "boss", admin=admin, owner=owner)
        with db.begin() as conn, pytest.raises(apikeys.KeyRefused):
            apikeys.create(conn, "boss", "anything")

    def test_refused_for_nobody(self, db):
        with db.begin() as conn, pytest.raises(apikeys.KeyRefused):
            apikeys.create(conn, "nobody-here", "anything")

    def test_stops_working_when_its_account_is_promoted(self, anon_client, db, reader):
        uid, _kid, key, prefix = reader
        with db.begin() as conn:
            conn.execute(text("UPDATE users SET is_admin = TRUE WHERE id = :u"), {"u": str(uid)})
        r = anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        assert r.status_code == 401


class TestRefusedKeys:
    def test_revoked(self, anon_client, db, reader):
        _uid, kid, key, prefix = reader
        with db.begin() as conn:
            assert apikeys.revoke(conn, kid)
            assert not apikeys.revoke(conn, kid)
        r = anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        assert r.status_code == 401

    def test_unknown(self, anon_client):
        r = anon_client.get("/api/browse", headers=_bearer("hk_not-a-real-key"))
        assert r.status_code == 401

    def test_unknown_keys_count_as_failed_sign_ins(self, anon_client):
        for _ in range(throttle.SIGN_IN.allowed):
            assert anon_client.get("/api/browse",
                                   headers=_bearer("hk_guess")).status_code == 401
        assert anon_client.get("/api/browse", headers=_bearer("hk_guess")).status_code == 429

    def test_a_key_is_throttled(self, anon_client, reader, monkeypatch):
        _uid, _kid, key, prefix = reader
        monkeypatch.setattr(apikeys, "KEY_USE", throttle.Limit(3, timedelta(minutes=10)))
        url = f"/api/browse?path={prefix}/Music"
        codes = [anon_client.get(url, headers=_bearer(key)).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]


class TestRecord:
    @pytest.mark.parametrize("path,audited", [
        ("/api/stream/{id}", True),
        ("/api/thumb/{id}", True),
        ("/api/documents/{id}", True),
        ("/api/items/{id}/url", False),
        ("/api/browse", False),
        ("/api/search", False),
    ])
    def test_what_counts_as_opening_a_file(self, path, audited):
        item = str(uuid.uuid4())
        m = apikeys._OPENED.match(path.format(id=item))
        assert bool(m) is audited
        if m:
            assert m.group(1) == item

    def test_last_used_is_kept(self, anon_client, db, reader):
        _uid, kid, key, prefix = reader
        anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        with db.connect() as conn:
            used = conn.execute(text("SELECT last_used_at FROM api_keys WHERE id = :k"),
                                {"k": str(kid)}).scalar_one()
        assert used is not None

    def test_opened_files_are_audited(self, anon_client, db, reader):
        _uid, kid, key, _prefix = reader
        track = _item(db, "03 - Tagged Track.wav")
        url = anon_client.get(f"/api/items/{track}/url", headers=_bearer(key)).json()["url"]
        assert anon_client.get(url, headers=_bearer(key)).status_code == 200
        with db.connect() as conn:
            rows = conn.execute(
                text("SELECT detail FROM audit_log WHERE event = 'apikey.read'")
            ).scalars().all()
        assert {"item": str(track), "key": str(kid)} in rows

    def test_a_listing_is_not_an_opened_file(self, anon_client, db, reader):
        _uid, kid, key, prefix = reader
        anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        with db.connect() as conn:
            # The audit log outlives every fixture, so only this key's rows count.
            n = conn.execute(
                text("SELECT count(*) FROM audit_log "
                     "WHERE event = 'apikey.read' AND detail->>'key' = :k"),
                {"k": str(kid)},
            ).scalar_one()
        assert n == 0

    def test_the_key_is_never_written_down(self, anon_client, db, reader, caplog):
        _uid, _kid, key, prefix = reader
        caplog.set_level(logging.DEBUG)
        track = _item(db, "03 - Tagged Track.wav")
        url = anon_client.get(f"/api/items/{track}/url", headers=_bearer(key)).json()["url"]
        anon_client.get(url, headers=_bearer(key))
        anon_client.get(f"/api/browse?path={prefix}/Music", headers=_bearer(key))
        anon_client.post("/api/zones", headers=_bearer(key), json={})
        assert key not in caplog.text
        secret = key[len(apikeys.PREFIX):]
        with db.connect() as conn:
            for table in ("audit_log", "api_keys"):
                dump = conn.execute(text(f"SELECT t::text FROM {table} t")).scalars().all()  # noqa: S608 - a constant
                assert not any(secret in row for row in dump), table

    def test_the_command_line_prints_the_key_once(self, db, user, capsys):
        _account(db, "helper")
        assert apikeys.main(["create", "--account", "helper", "--name", "Test"]) == 0
        out = capsys.readouterr()
        key = out.out.strip()
        assert key.startswith(apikeys.PREFIX)
        assert key not in out.err
        assert apikeys.main(["list"]) == 0
        assert key not in capsys.readouterr().out

    def test_the_command_line_refuses_an_administrator(self, db, user, capsys):
        assert apikeys.main(["create", "--account", "tester", "--name", "Test"]) == 1
        assert "ordinary" in capsys.readouterr().err
