import asyncio
from datetime import UTC, datetime

from app.core.config import DEMO_WORKSPACE_ID
from app.repositories.memory import InMemoryPhase1Store
from app.services.demo_seed import DEMO_NOTES_SOURCE_ID


async def test_budget_serializes_and_resets():
    store = InMemoryPhase1Store()
    results = await asyncio.gather(*(store.reserve_pdf_transfer(202612, 5, 10) for _ in range(3)))
    assert sum(results) == 2
    assert await store.reserve_pdf_transfer(202701, 10, 10)


async def test_conditional_range_and_budget(async_client, offline_settings):
    path = f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{DEMO_NOTES_SOURCE_ID}/file"
    store = async_client._transport.app.state.phase1_store
    now = datetime.now(UTC)
    limit = offline_settings.max_monthly_pdf_transfer_mb * 1024**2
    assert await store.reserve_pdf_transfer(now.year * 100 + now.month, limit - 5, limit)
    assert (await async_client.get(path, headers={"Range": "bytes=42-1"})).status_code == 416
    response = await async_client.get(path, headers={"Range": "bytes=0-4"})
    assert response.status_code == 206 and response.content == b"%PDF-"
    cached = await async_client.get(path, headers={"If-None-Match": response.headers["ETag"]})
    assert cached.status_code == 304
    blocked = await async_client.get(path)
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "PDF_TRANSFER_LIMIT_REACHED"
