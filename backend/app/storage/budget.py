from datetime import UTC, datetime

from app.core.config import Settings
from app.core.errors import AppError
from app.repositories.protocols import Phase1Store


async def reserve_pdf_read(store: Phase1Store, settings: Settings, size: int) -> None:
    now = datetime.now(UTC)
    limit = settings.max_monthly_pdf_transfer_mb * 1024 * 1024
    if not await store.reserve_pdf_transfer(now.year * 100 + now.month, size, limit):
        raise AppError(
            status_code=503,
            code="PDF_TRANSFER_LIMIT_REACHED",
            message="Monthly PDF transfer budget reached. Please retry next month.",
            retryable=True,
        )
