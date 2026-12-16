from __future__ import annotations

import io
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.core.config import Settings
from app.core.errors import AppError
from app.storage.offline import OfflineNoopStorageAdapter
from app.storage.s3_adapter import S3CompatibleStorageAdapter


class FakeS3Client:
    """In-memory mock of boto3 S3 client verifying private bucket & range semantics."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def put_object(
        self, *, Bucket: str, Key: str, Body: Any, ContentType: str
    ) -> dict[str, Any]:
        raw = Body.read() if hasattr(Body, "read") else bytes(Body)
        self.objects[(Bucket, Key)] = (raw, ContentType)
        return {"ETag": '"fake-etag-123"'}

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "404", "Message": "Not Found"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "HeadObject",
            )
        raw, content_type = self.objects[(Bucket, Key)]
        return {
            "ContentLength": len(raw),
            "ContentType": content_type,
            "ETag": '"fake-etag-123"',
        }

    def get_object(
        self, *, Bucket: str, Key: str, Range: str | None = None
    ) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "NoSuchKey", "Message": "Missing"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "GetObject",
            )
        raw, content_type = self.objects[(Bucket, Key)]
        total = len(raw)
        content_range = None
        sliced = raw
        if Range and Range.startswith("bytes="):
            start_s, end_s = Range[len("bytes=") :].split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            sliced = raw[start : end + 1]
            content_range = f"bytes {start}-{min(end, total - 1)}/{total}"
        return {
            "Body": io.BytesIO(sliced),
            "ContentLength": len(sliced),
            "ContentRange": content_range,
            "ContentType": content_type,
            "ETag": '"fake-etag-123"',
        }

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop((Bucket, Key), None)
        return {}


async def test_s3_adapter_put_head_range_and_delete() -> None:
    fake = FakeS3Client()
    adapter = S3CompatibleStorageAdapter(
        bucket="coursework-pdfs", addressing_style="path", client=fake
    )

    payload = b"%PDF-1.7\n0123456789abcdef"
    meta = await adapter.put_object("sha256/abc.pdf", payload)
    assert meta.size_bytes == len(payload)
    assert meta.etag == "fake-etag-123"

    head = await adapter.head_object("sha256/abc.pdf")
    assert head is not None
    assert head.size_bytes == len(payload)

    stream = await adapter.get_object_range("sha256/abc.pdf", start=0, end=7)
    chunks = [chunk async for chunk in stream.body]
    assert b"".join(chunks) == b"%PDF-1.7"
    assert stream.content_range == f"bytes 0-7/{len(payload)}"
    assert stream.total_size == len(payload)

    await adapter.delete_object("sha256/abc.pdf")
    assert await adapter.head_object("sha256/abc.pdf") is None


async def test_offline_storage_adapter_blocks_writes_without_cloud_calls() -> None:
    adapter = OfflineNoopStorageAdapter()
    assert await adapter.head_object("any-key") is None
    with pytest.raises(AppError) as exc:
        await adapter.put_object("any-key", b"%PDF-1.7")
    assert exc.value.status_code == 503
    assert exc.value.code == "OFFLINE_DEMO_MODE"


def test_s3_adapter_from_settings_configures_neon_checksum_and_s3v4() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        offline_demo_mode=False,
        database_url="postgresql+asyncpg://user:pass@ep-test.aws.neon.tech/neondb?sslmode=require",
        neon_auth_issuer="https://ep-test.aws.neon.tech",
        neon_auth_audience="https://ep-test.aws.neon.tech",
        neon_auth_jwks_url="https://ep-test.aws.neon.tech/neondb/auth/.well-known/jwks.json",
        object_storage_endpoint="https://s3.us-east-1.amazonaws.com",
        object_storage_region="auto",
        object_storage_bucket="coursework-pdfs",
        object_storage_access_key_id="key-id-123",
        object_storage_secret_access_key="secret-key-123",
        object_storage_addressing_style="path",
    )

    mock_client = MagicMock()
    with patch("app.storage.s3_adapter.boto3.client", return_value=mock_client) as boto_mock:
        adapter = S3CompatibleStorageAdapter.from_settings(settings)

    assert adapter._client is mock_client
    boto_mock.assert_called_once()
    _, kwargs = boto_mock.call_args
    cfg = kwargs["config"]
    assert cfg.signature_version == "s3v4"
    assert cfg.s3 == {"addressing_style": "path"}
    assert cfg.request_checksum_calculation == "when_required"
    assert cfg.response_checksum_validation == "when_required"


async def test_s3_adapter_put_object_wraps_botocore_error_as_502() -> None:
    mock_client = MagicMock()
    mock_client.put_object.side_effect = EndpointConnectionError(
        endpoint_url="https://storage.example.test"
    )
    adapter = S3CompatibleStorageAdapter(
        bucket="coursework-pdfs", addressing_style="path", client=mock_client
    )

    with pytest.raises(AppError) as exc:
        await adapter.put_object("sha256/abc.pdf", b"%PDF-1.7")

    assert exc.value.status_code == 502
    assert exc.value.code == "OBJECT_STORAGE_ERROR"
    assert exc.value.retryable is True
