from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import UUID

from app.providers.offline_provider import offline_question_terms
from app.retrieval.rrf import FusedChunk

_MARKERS = re.compile(r"\[\s*([0-9]+(?:\s*,\s*[0-9]+)*)\s*\]")


# Some models use full-width brackets with optional line references despite the requested [index] format.
# Only the excerpt index is meaningful. PDF locations always come from stored chunks.
_PROVIDER_REF = re.compile(r"【([1-9][0-9]{0,5})(?:†L[0-9]{1,8}(?:-L?[0-9]{1,8})?)?】")


async def normalize_pdf_citations(stream: AsyncIterator[str]) -> AsyncIterator[str]:
    """Convert provider references without buffering the entire response."""
    pending = ""
    async for delta in stream:
        text = pending + delta
        pending = ""
        start = text.rfind("【")
        if start >= 0 and len(text) - start < 32 and "】" not in text[start:]:
            pending = text[start:]
            text = text[:start]
        if text:
            yield _PROVIDER_REF.sub(r"[\1]", text)
    if pending:
        yield pending


def extract_citation_indices(answer_text: str, item_count: int) -> list[int]:
    """Return unique 1-based cited indices in order of appearance within 1..item_count."""
    if item_count <= 0:
        return []
    indices: list[int] = []
    seen: set[int] = set()
    max_digits = len(str(item_count))
    for match in _MARKERS.finditer(answer_text):
        for value in match[1].split(","):
            digits = value.strip().lstrip("0")
            if not digits or len(digits) > max_digits:
                continue
            index = int(digits)
            if index > item_count or index in seen:
                continue
            seen.add(index)
            indices.append(index)
    return indices


def extract_and_validate_citations(
    answer_text: str,
    included_chunks: Sequence[FusedChunk],
) -> list[dict[str, Any]]:
    items = []
    seen: set[UUID] = set()
    for index in extract_citation_indices(answer_text, len(included_chunks)):
        chunk = included_chunks[index - 1]
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        citation = chunk_citation(chunk)
        if len(chunk.page_segments_json) > 1:
            _focus_cited_page(citation, chunk, answer_text)
        items.append(citation)
    return items


def _focus_cited_page(citation: dict[str, Any], chunk: FusedChunk, answer: str) -> None:
    """Keep the whole range unless one stored segment clearly matches the answer."""
    terms = offline_question_terms(answer)
    ranked = sorted(
        (
            (len(terms & offline_question_terms(str(seg.get("text", "")))), seg)
            for seg in chunk.page_segments_json
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    score, best = ranked[0]
    page = best.get("page_number")
    method = best.get("extraction_method")
    if score < 2 or score == ranked[1][0]:
        return
    if type(page) is not int or not chunk.page_start <= page <= chunk.page_end:
        return
    if method not in ("ocr", "embedded"):
        return
    citation.update(
        page_start=page, page_end=page, extraction_method=method,
        excerpt=" ".join(best["text"].split())[:320].rstrip(),
    )


def chunk_citation(chunk: FusedChunk) -> dict[str, Any]:
    return {
        "chunk_id": str(chunk.chunk_id),
        "source_id": str(chunk.source_id),
        "source_name": chunk.source_name,
        "page_start": chunk.page_start,
        "page_end": chunk.page_end,
        "excerpt": " ".join(chunk.text.split())[:320].rstrip(),
        "extraction_method": chunk.extraction_method.value,
    }
