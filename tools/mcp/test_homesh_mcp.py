"""The MCP server against a fake Homesh: what each tool returns, and how.

Run in CI with nothing but tools/mcp/requirements.txt and pytest:

    python -m pytest tools/mcp -q
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))

import homesh_mcp as hm  # noqa: E402

KEY = "hk_test-key-for-a-fake-server"
FOLDER = "/local/test/Stuff"

PHOTO = "11111111-1111-4111-8111-111111111111"
PDF = "22222222-2222-4222-8222-222222222222"
NOTES = "33333333-3333-4333-8333-333333333333"
CLIP = "44444444-4444-4444-8444-444444444444"
SONG = "55555555-5555-4555-8555-555555555555"
SHEET = "66666666-6666-4666-8666-666666666666"
GONE = "77777777-7777-4777-8777-777777777777"
OTHER = "88888888-8888-4888-8888-888888888888"
HEIC = "99999999-9999-4999-8999-999999999999"


def _png(w, h) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (40, 90, 120)).save(out, format="PNG")
    return out.getvalue()


def _webp(w, h) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (w, h), (90, 40, 120)).save(out, format="WEBP")
    return out.getvalue()


def _pdf(words: str) -> bytes:
    stream = f"BT /F1 12 Tf 10 100 Td ({words}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


LONG_TEXT = "word " * 30_000  # 150,000 characters

FILES = [
    {"item_id": PHOTO, "filename": "beach.png", "ext": "png", "kind": "photo", "size": 1000,
     "duration_ms": None, "meta": {}, "mtime": "2020-01-01T00:00:00", "available": True},
    {"item_id": PDF, "filename": "manual.pdf", "ext": "pdf", "kind": "doc", "size": 900,
     "duration_ms": None, "meta": {}, "mtime": None, "available": True},
    {"item_id": NOTES, "filename": "notes.md", "ext": "md", "kind": "doc", "size": 150_000,
     "duration_ms": None, "meta": {}, "mtime": None, "available": True},
    {"item_id": CLIP, "filename": "clip.mkv", "ext": "mkv", "kind": "video", "size": 5_000_000,
     "duration_ms": 3_725_000, "meta": {}, "mtime": None, "available": True},
    {"item_id": SONG, "filename": "01 - Song.flac", "ext": "flac", "kind": "audio",
     "size": 30_000_000, "duration_ms": 245_000,
     "meta": {"artist": "Some Band", "title": "A Song"}, "mtime": None, "available": True},
    {"item_id": SHEET, "filename": "budget.xlsx", "ext": "xlsx", "kind": "doc", "size": 800,
     "duration_ms": None, "meta": {}, "mtime": None, "available": True},
    {"item_id": GONE, "filename": "far.png", "ext": "png", "kind": "photo", "size": 10,
     "duration_ms": None, "meta": {}, "mtime": None, "available": False},
    {"item_id": OTHER, "filename": "data.bin", "ext": "bin", "kind": "other", "size": 10,
     "duration_ms": None, "meta": {}, "mtime": None, "available": True},
    {"item_id": HEIC, "filename": "phone.heic", "ext": "heic", "kind": "photo", "size": 10,
     "duration_ms": None, "meta": {}, "mtime": None, "available": True},
]

BYTES = {
    PHOTO: _png(3000, 2000),
    PDF: _pdf("Hello from a manual"),
    NOTES: LONG_TEXT.encode(),
    OTHER: b"\x00\x01",
    HEIC: b"not a picture Pillow opens",
}

TOKEN = "abc+def/ghi="  # noqa: S105 - what the fake server signs, not a secret


class FakeHomesh:
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"detail": "this key does not work"})
        if request.method != "GET":
            return httpx.Response(403, json={"detail": "a reading key can only read"})
        path, q = request.url.path, request.url.params
        if path == "/api/browse":
            if q.get("path") == "/":
                return httpx.Response(200, json={"path": "/", "dirs": [
                    {"name": "Test", "path": "/local/test"}], "files": []})
            if q.get("path") == FOLDER:
                return httpx.Response(200, json={"path": FOLDER, "online": True,
                                                 "dirs": [], "files": FILES})
            return httpx.Response(404, json={"detail": "no such folder"})
        if path == "/api/search":
            hits = [{"item_id": f["item_id"], "filename": f["filename"], "path": FOLDER,
                     "kind": f["kind"], "size": f["size"], "available": True}
                    for f in FILES if q["q"].lower() in f["filename"].lower()]
            return httpx.Response(200, json=hits)
        parts = path.strip("/").split("/")
        if parts[:2] == ["api", "items"] and parts[3:] == ["url"]:
            if parts[2] == GONE:
                return httpx.Response(503, json={
                    "detail": "this file is on a drive that is not connected right now"})
            return httpx.Response(200, json={
                "url": f"/api/stream/{parts[2]}?t=abc%2Bdef%2Fghi%3D", "expires_in": 300})
        if parts[:2] == ["api", "stream"]:
            if q.get("t") != TOKEN:
                return httpx.Response(403, json={"detail": "invalid media token"})
            return httpx.Response(200, content=BYTES[parts[2]])
        if parts[:2] == ["api", "thumb"]:
            if parts[2] in (CLIP, HEIC) or q.get("size") == "screen":
                return httpx.Response(200, content=_webp(640, 360))
            return httpx.Response(404, json={"detail": "no thumbnail"})
        if parts[:2] == ["api", "documents"]:
            return httpx.Response(200, content=_pdf("Budget for the year"))
        return httpx.Response(403, json={"detail": "a reading key can only read"})


@pytest.fixture
def fake():
    return FakeHomesh()


@pytest.fixture
def homesh(fake):
    return hm.Homesh("http://localhost:8080", KEY, transport=httpx.MockTransport(fake))


@pytest.fixture
def listed(homesh):
    homesh.list_folder(FOLDER)
    return homesh


class TestListing:
    def test_top(self, homesh):
        out = homesh.list_folder("")
        assert out["folders"] == [{"name": "Test", "path": "/local/test"}]
        assert out["files"] == []

    def test_rows(self, homesh):
        out = homesh.list_folder(FOLDER)
        row = out["files"][0]
        assert row == {"id": PHOTO, "name": "beach.png", "path": f"{FOLDER}/beach.png",
                       "kind": "photo", "size": 1000, "date": "2020-01-01T00:00:00",
                       "available": True}
        assert {r["kind"] for r in out["files"]} == {"photo", "document", "video", "song",
                                                     "other"}

    def test_search_rows_have_the_same_shape(self, homesh):
        hits = homesh.search("beach")
        assert [h["name"] for h in hits] == ["beach.png"]
        assert hits[0]["path"] == f"{FOLDER}/beach.png"
        assert set(hits[0]) == {"id", "name", "path", "kind", "size", "date", "available"}

    def test_search_passes_under(self, homesh, fake):
        homesh.search("song", under=FOLDER)
        assert fake.requests[-1].url.params["under"] == FOLDER

    def test_an_empty_search_is_a_sentence(self, homesh):
        with pytest.raises(hm.Refused, match="search for"):
            homesh.search("  ")

    def test_every_request_carries_the_key_and_is_a_get(self, listed, fake):
        listed.get_file(PHOTO)
        listed.get_file(PDF)
        assert fake.requests
        assert all(r.method == "GET" for r in fake.requests)
        assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in fake.requests)


class TestOpening:
    def test_a_photo_is_scaled(self, listed):
        header, (data, fmt) = listed.get_file(PHOTO)
        assert "beach.png" in header and f"{FOLDER}/beach.png" in header
        assert fmt == "jpeg"
        with Image.open(io.BytesIO(data)) as img:
            assert max(img.size) == hm.MAX_SIDE
            assert img.size == (1568, 1045)

    def test_a_photo_pillow_cannot_open_uses_the_servers_copy(self, listed, fake):
        _header, (data, _fmt) = listed.get_file(HEIC)
        assert fake.requests[-1].url.params["size"] == "screen"
        with Image.open(io.BytesIO(data)) as img:
            assert img.size == (640, 360)

    def test_a_pdf_is_text(self, listed):
        (body,) = listed.get_file(PDF)
        assert "manual.pdf" in body
        assert "Hello from a manual" in body
        assert hm.UNTRUSTED in body

    def test_an_office_document_is_read_through_the_server(self, listed, fake):
        (body,) = listed.get_file(SHEET)
        assert "Budget for the year" in body
        assert fake.requests[-1].url.path == f"/api/documents/{SHEET}"

    def test_the_text_cap(self, listed):
        (body,) = listed.get_file(NOTES)
        assert "only the first 100,000 of 150,000 characters" in body
        assert len(body) < hm.MAX_CHARS + 1000

    def test_a_video_is_a_picture_and_a_length(self, listed):
        header, (_data, fmt) = listed.get_file(CLIP)
        assert "Length: 1:02:05" in header
        assert "Size: 5,000,000 bytes" in header
        assert fmt == "jpeg"

    def test_a_song_is_its_tags(self, listed, fake):
        before = len(fake.requests)
        (body,) = listed.get_file(SONG)
        assert "artist: Some Band" in body and "title: A Song" in body
        assert "Length: 4:05" in body
        # Nothing is downloaded for a song.
        assert len(fake.requests) == before

    def test_a_song_found_by_search_gets_its_tags_from_its_folder(self, homesh):
        homesh.search("song")
        (body,) = homesh.get_file(SONG)
        assert "artist: Some Band" in body

    def test_anything_else_is_its_details(self, listed):
        (body,) = listed.get_file(OTHER)
        assert "only its details" in body


class TestRefusals:
    def test_a_drive_that_is_off(self, listed):
        with pytest.raises(hm.Refused, match="drive that is off"):
            listed.get_file(GONE)

    def test_an_id_never_handed_out(self, homesh):
        with pytest.raises(hm.Refused, match="List its folder or search"):
            homesh.get_file(PHOTO)

    def test_not_an_id(self, homesh):
        with pytest.raises(hm.Refused, match="not a file id"):
            homesh.get_file("../../etc/passwd")

    def test_a_folder_it_cannot_read(self, homesh):
        with pytest.raises(hm.Refused, match="not in the folder this key can read"):
            homesh.list_folder("/local/elsewhere")

    def test_a_wrong_key(self, fake):
        h = hm.Homesh("http://localhost:8080", "hk_wrong", transport=httpx.MockTransport(fake))
        with pytest.raises(hm.Refused, match="did not accept the key"):
            h.list_folder("")

    def test_homesh_not_running(self):
        def down(request):
            raise httpx.ConnectError("refused", request=request)

        h = hm.Homesh("http://localhost:8080", KEY, transport=httpx.MockTransport(down))
        with pytest.raises(hm.Refused, match="not answering"):
            h.list_folder("")

    @pytest.mark.parametrize("url", ["http://192.0.2.10:8080", "http://example.com",
                                     "file:///etc/passwd"])
    def test_only_this_pc(self, url):
        with pytest.raises(hm.Refused, match="this PC"):
            hm.Homesh(url, KEY)

    def test_no_key_file(self, tmp_path):
        with pytest.raises(hm.Refused, match="reader-key.ps1"):
            hm.read_key(tmp_path / "missing")

    def test_a_key_file(self, tmp_path):
        (tmp_path / "k").write_text(KEY + "\r\n")
        assert hm.read_key(tmp_path / "k") == KEY


class TestTheServer:
    @pytest.fixture
    def server(self, fake):
        return hm.build_server(
            lambda: hm.Homesh("http://localhost:8080", KEY, transport=httpx.MockTransport(fake))
        )

    def test_every_tool_only_reads(self, server):
        tools = asyncio.run(server.list_tools())
        assert {t.name for t in tools} == {"list_folder", "search", "get_file"}
        for t in tools:
            assert t.annotations.read_only_hint is True
            assert t.annotations.destructive_hint is False

    def test_a_listing_is_json_text(self, server):
        result = asyncio.run(server.call_tool("list_folder", {"path": FOLDER}))
        body = json.loads(result.content[0].text)
        assert body["files"][0]["name"] == "beach.png"

    def test_a_photo_is_image_content(self, server):
        asyncio.run(server.call_tool("list_folder", {"path": FOLDER}))
        result = asyncio.run(server.call_tool("get_file", {"id": PHOTO}))
        kinds = [c.type for c in result.content]
        assert kinds == ["text", "image"]
        assert result.content[1].mime_type == "image/jpeg"

    def test_a_refusal_is_a_sentence(self, server):
        from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

        asyncio.run(server.call_tool("list_folder", {"path": FOLDER}))
        with pytest.raises(ToolError) as exc:
            asyncio.run(server.call_tool("get_file", {"id": GONE}))
        # Anticipated, so the model reads the sentence rather than "error executing".
        assert not isinstance(exc.value, UnexpectedToolError)
        assert str(exc.value).endswith(
            "That file is on a drive that is off or not connected right now.")


class TestUntrustedFiles:
    def test_text_without_a_byte_order_mark_is_not_read_as_utf16(self):
        # Eight bytes of Latin-1: decoded as UTF-16 they are four CJK characters.
        assert hm.decode(b"caf\xe9 ok!") == "caf\xe9 ok!"

    def test_utf16_with_its_mark_is_read(self):
        assert hm.decode("Grüße".encode("utf-16")) == "Grüße"

    def test_utf8_is_read(self):
        assert hm.decode("Grüße".encode()) == "Grüße"

    def test_a_document_pypdf_trips_over_is_a_sentence(self, monkeypatch):
        import pypdf

        def broken(*_a, **_k):
            raise pypdf.errors.DependencyError("cryptography is required for AES")

        monkeypatch.setattr(pypdf, "PdfReader", broken)
        with pytest.raises(hm.Refused, match="could not be read"):
            hm.pdf_text(_pdf("anything"))

    def test_a_decompression_bomb_is_a_sentence(self, monkeypatch):
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
        with pytest.raises(hm.Refused, match="could not be read"):
            hm.scaled(_png(100, 100))

    def test_a_bomb_falls_back_to_the_servers_copy(self, listed, fake, monkeypatch):
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1_000_000)
        _header, (data, _fmt) = listed.get_file(PHOTO)
        assert fake.requests[-1].url.params["size"] == "screen"


def _pages(texts: list[str]) -> bytes:
    """A PDF with one page per string."""
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for words in texts:
        writer.add_page(PdfReader(io.BytesIO(_pdf(words))).pages[0])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class TestLongDocuments:
    def test_pages_come_a_stretch_at_a_time(self, monkeypatch):
        monkeypatch.setattr(hm, "MAX_CHARS", 40)
        pdf = _pages([f"page{n}text page{n}text" for n in range(1, 6)])
        first = hm.pdf_text(pdf)
        assert "[Page 1]" in first and "page1text" in first
        assert "[Page 3]" not in first
        assert "from_page=3" in first and "of 5" in first
        rest = hm.pdf_text(pdf, from_page=5)
        assert "page5text" in rest and "the end of the document" in rest

    def test_a_page_past_the_end_says_so(self):
        assert "there is no page 9" in hm.pdf_text(_pages(["a", "b"]), from_page=9)

    def test_a_pdf_larger_than_the_photo_limit_is_still_read(self, listed, fake, monkeypatch):
        monkeypatch.setattr(hm, "MAX_FETCH", 10)
        (body,) = listed.get_file(PDF)
        assert "Hello from a manual" in body

    def test_paging_does_not_fetch_the_file_again(self, listed, fake):
        listed.get_file(PDF)
        fetched = len(fake.requests)
        listed.get_file(PDF, 1)
        assert len(fake.requests) == fetched


def _blank(pages: int) -> bytes:
    """A PDF of pages with no text, as a scan has."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=300, height=400)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class TestScannedDocuments:
    def test_scanned_pages_come_as_pictures_a_few_at_a_time(self):
        parts = hm.scanned_pages(_blank(6))
        images = [p for p in parts if isinstance(p, tuple)]
        assert len(images) == hm.SCAN_PAGES
        assert all(fmt == "jpeg" for _d, fmt in images)
        with Image.open(io.BytesIO(images[0][0])) as img:
            assert max(img.size) == hm.MAX_SIDE
        assert "from_page=5" in parts[-1]
        rest = hm.scanned_pages(_blank(6), from_page=5)
        assert len([p for p in rest if isinstance(p, tuple)]) == 2
        assert "the end of the document" in rest[-1]

    def test_a_scanned_pdf_is_opened_as_pictures(self, listed, monkeypatch):
        monkeypatch.setitem(BYTES, PDF, _blank(2))
        header, *rest = listed.get_file(PDF)
        assert "they follow as pictures" in header
        assert sum(isinstance(p, tuple) for p in rest) == 2

    def test_pages_that_cannot_be_drawn_are_a_sentence(self):
        with pytest.raises(hm.Refused, match="could not be drawn"):
            hm.scanned_pages(b"%PDF-1.4 not really")
