from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, BinaryIO

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings
from app.core.errors import AppError
from app.storage.protocol import ObjectRangeStream, StoredObjectMetadata

_STREAM_CHUNK_BYTES = 64 * 1024


class S3CompatibleStorageAdapter:
    """Private S3-compatible adapter for Neon Object Storage (no local disk writes)."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        region_name: str = "auto",
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        addressing_style: str = "path",
        client: Any | None = None,
    ) -> None:
        self._bucket = bucket
        self._addressing_style = addressing_style
        if client is not None:
            self._client = client
        else:
            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                region_name=region_name,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                config=BotoConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": addressing_style},
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> S3CompatibleStorageAdapter:
        return cls(
            bucket=settings.object_storage_bucket,
            endpoint_url=settings.object_storage_endpoint,
            region_name=settings.object_storage_region,
            access_key_id=(
                settings.object_storage_access_key_id.get_secret_value()
                if settings.object_storage_access_key_id
                else None
            ),
            secret_access_key=(
                settings.object_storage_secret_access_key.get_secret_value()
                if settings.object_storage_secret_access_key
                else None
            ),
            addressing_style=settings.object_storage_addressing_style,
        )

    @staticmethod
    def _is_not_found(exc: ClientError) -> bool:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return code in {"404", "NoSuchKey", "NotFound"} or status == 404

    async def put_object(
        self,
        key: str,
        data: bytes | BinaryIO,
        *,
        content_type: str = "application/pdf",
    ) -> StoredObjectMetadata:
        size_bytes = len(data) if isinstance(data, (bytes, bytearray)) else 0
        try:
            response = await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
            )
        except (ClientError, BotoCoreError) as exc:
            raise AppError(
                status_code=502,
                code="OBJECT_STORAGE_ERROR",
                message="Failed to store object in private storage.",
                retryable=True,
            ) from exc

        if size_bytes == 0:
            head = await self.head_object(key)
            size_bytes = head.size_bytes if head else 0

        raw_etag = response.get("ETag")
        etag = raw_etag.strip('"') if isinstance(raw_etag, str) else None
        return StoredObjectMetadata(
            size_bytes=size_bytes,
            etag=etag,
            content_type=content_type,
        )

    async def head_object(self, key: str) -> StoredObjectMetadata | None:
        try:
            response = await asyncio.to_thread(
                self._client.head_object,
                Bucket=self._bucket,
                Key=key,
            )
        except (ClientError, BotoCoreError) as exc:
            if isinstance(exc, ClientError) and self._is_not_found(exc):
                return None
            raise AppError(
                status_code=502,
                code="OBJECT_STORAGE_ERROR",
                message="Failed to inspect stored object.",
                retryable=True,
            ) from exc

        raw_etag = response.get("ETag")
        return StoredObjectMetadata(
            size_bytes=int(response.get("ContentLength", 0)),
            etag=raw_etag.strip('"') if isinstance(raw_etag, str) else None,
            content_type=str(response.get("ContentType", "application/pdf")),
        )

    async def get_object_range(
        self,
        key: str,
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> ObjectRangeStream:
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if start is not None or end is not None:
            range_start = "" if start is None else str(start)
            range_end = "" if end is None else str(end)
            params["Range"] = f"bytes={range_start}-{range_end}"

        try:
            response = await asyncio.to_thread(self._client.get_object, **params)
        except (ClientError, BotoCoreError) as exc:
            if isinstance(exc, ClientError) and self._is_not_found(exc):
                raise AppError(
                    status_code=404,
                    code="SOURCE_FILE_NOT_FOUND",
                    message="Stored document file was not found.",
                ) from exc
            raise AppError(
                status_code=502,
                code="OBJECT_STORAGE_ERROR",
                message="Failed to read stored object.",
                retryable=True,
            ) from exc

        streaming_body = response["Body"]
        content_length = int(response.get("ContentLength", 0))
        content_range = response.get("ContentRange")
        total_size = content_length
        if isinstance(content_range, str) and "/" in content_range:
            tail = content_range.rsplit("/", 1)[-1]
            if tail.isdigit():
                total_size = int(tail)

        async def _iter_chunks() -> AsyncIterator[bytes]:
            try:
                while True:
                    chunk = await asyncio.to_thread(streaming_body.read, _STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk
            finally:
                close_fn = getattr(streaming_body, "close", None)
                if callable(close_fn):
                    await asyncio.to_thread(close_fn)

        raw_etag = response.get("ETag")
        return ObjectRangeStream(
            body=_iter_chunks(),
            content_length=content_length,
            total_size=total_size,
            content_range=content_range if isinstance(content_range, str) else None,
            etag=raw_etag.strip('"') if isinstance(raw_etag, str) else None,
            content_type=str(response.get("ContentType", "application/pdf")),
        )

    async def delete_object(self, key: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.delete_object,
                Bucket=self._bucket,
                Key=key,
            )
        except (ClientError, BotoCoreError) as exc:
            if isinstance(exc, ClientError) and self._is_not_found(exc):
                return
            raise AppError(
                status_code=502,
                code="OBJECT_STORAGE_ERROR",
                message="Failed to delete stored object.",
                retryable=True,
            ) from exc
