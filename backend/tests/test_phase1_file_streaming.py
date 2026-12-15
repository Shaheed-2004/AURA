from __future__ import annotations

from httpx import AsyncClient

from app.core.config import DEMO_WORKSPACE_ID
from app.services.demo_seed import DEMO_NOTES_SOURCE_ID


async def test_file_streaming_full_range_304_and_416_contracts(
    async_client: AsyncClient,
) -> None:
    base_url = (
        f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{DEMO_NOTES_SOURCE_ID}/file"
    )

    # Ensure source metadata never leaks object_key
    meta_res = await async_client.get(
        f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{DEMO_NOTES_SOURCE_ID}"
    )
    assert meta_res.status_code == 200
    assert "object_key" not in meta_res.json()

    # 1) Full 200 OK download
    r_full = await async_client.get(base_url)
    assert r_full.status_code == 200
    assert r_full.headers["accept-ranges"] == "bytes"
    assert r_full.headers["cache-control"] == "private, max-age=86400"
    assert r_full.headers["content-type"] == "application/pdf"
    assert (
        r_full.headers["content-disposition"]
        == 'inline; filename="OS_Algorithms_Lecture_Notes.pdf"'
    )
    etag = r_full.headers["etag"]
    assert etag.startswith('"sha256-') and etag.endswith('"')
    full_bytes = r_full.content
    total = len(full_bytes)
    assert int(r_full.headers["content-length"]) == total
    assert full_bytes.startswith(b"%PDF-")

    # 2) Byte range: bytes=0-15 -> 206 Partial Content
    r_range = await async_client.get(base_url, headers={"Range": "bytes=0-15"})
    assert r_range.status_code == 206
    assert r_range.headers["accept-ranges"] == "bytes"
    assert r_range.headers["etag"] == etag
    assert r_range.headers["cache-control"] == "private, max-age=86400"
    assert r_range.headers["content-range"] == f"bytes 0-15/{total}"
    assert int(r_range.headers["content-length"]) == 16
    assert r_range.content == full_bytes[:16]

    # 3) Open-ended and suffix ranges -> 206 Partial Content
    r_open = await async_client.get(base_url, headers={"Range": f"bytes={total - 20}-"})
    assert r_open.status_code == 206
    assert r_open.headers["content-range"] == f"bytes {total - 20}-{total - 1}/{total}"
    assert r_open.content == full_bytes[-20:]

    r_suffix = await async_client.get(base_url, headers={"Range": "bytes=-12"})
    assert r_suffix.status_code == 206
    assert r_suffix.headers["content-range"] == f"bytes {total - 12}-{total - 1}/{total}"
    assert r_suffix.content == full_bytes[-12:]

    # 4) Unsatisfiable / invalid ranges -> 416 with Content-Range: bytes */total
    for bad_range in (
        f"bytes={total}-{total + 10}",
        "bytes=20-10",
        "bytes=0-1,2-3",
        "items=0-10",
    ):
        r_bad = await async_client.get(base_url, headers={"Range": bad_range})
        assert r_bad.status_code == 416
        assert r_bad.headers["content-range"] == f"bytes */{total}"
        assert r_bad.json()["error"]["code"] == "RANGE_NOT_SATISFIABLE"

    # 5) If-None-Match -> 304 Not Modified with empty body
    r_304 = await async_client.get(base_url, headers={"If-None-Match": etag})
    assert r_304.status_code == 304
    assert r_304.content == b""
    assert r_304.headers["etag"] == etag
    assert r_304.headers["cache-control"] == "private, max-age=86400"


def test_range_header_rejects_oversized_or_non_ascii_numbers():
    from app.api.routes.sources import _parse_single_byte_range

    assert _parse_single_byte_range("bytes=" + "7" * 5000 + "-", 256) is None
    assert _parse_single_byte_range("bytes=²-4", 256) is None
