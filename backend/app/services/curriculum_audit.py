from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.core.errors import AppError
from app.db.models import DocType, ExtractionMethod, SourceStatus
from app.repositories.protocols import ChunkRecord, CurriculumAuditRecord, Phase1Store
from app.retrieval.rrf import FusedChunk
from app.retrieval.service import HybridRetrievalService
from app.services.citations import chunk_citation

ALGORITHM_VERSION = "hybrid-rrf-audit-v5"
MAX_TOPICS = 40
COMPARISON_TYPES = {DocType.NOTES, DocType.PYQ}

logger = logging.getLogger(__name__)
_MODULE = re.compile(
    r"^(?:module|unit|chapter)\s+(?:\d+|[ivxlcdm]+)(?!\w)(?:\s*[:.\-–—]\s*|\s+|$)",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^(?:[-–—•●▪*]\s*|\(?\d+(?:\.\d+)+(?:[.)])?\s+|\(?\d+[.)]\s+)")
# The comma inside "first-in, first-out" is not a syllabus topic separator.
_CLAUSE = re.compile(r"(?:;|,(?!\s*first[-‐‑–\s]+out\b))(?![^()]*\))", re.IGNORECASE)
_PAGE_NUMBER = re.compile(
    r"^\s*(?:page\s*)?\d+(?:\s*(?:of|/)\s*\d+)?\s*$",
    re.IGNORECASE,
)
_FOOTER_BOILERPLATE = re.compile(
    r"^(?:(?:copyright\s*)?(?:©|\(c\))(?:\s*\d{4})?|all rights reserved"
    r"|confidential(?:\s+(?:draft|document))?|internal use only|printed on\s+\d)\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"[^\W\d_]+[\d]*")
_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "for", "from", "how", "in",
    "into", "is", "it", "of", "on", "or", "the", "their", "to", "using", "was", "were",
    "what", "when", "where", "which", "why", "with", "study", "overview", "introduction",
    "basic", "concepts",
}


class AuditBackgroundTasks(Protocol):
    def add_task(self, func: Any, *args: Any, **kwargs: Any) -> None: ...


def _clean_topic(text: str) -> str:
    return " ".join(text.split()).strip(" .:;,-–—")


def _repeated_lines(chunks: Sequence[ChunkRecord]) -> set[str]:
    pages_by_line: dict[str, set[int]] = {}
    for chunk in chunks:
        segments = [
            seg for seg in chunk.page_segments_json
            if str(seg.get("text", "")).strip()
        ] or [{"page_number": chunk.page_start, "text": chunk.text}]
        for seg in segments:
            page_num = seg.get("page_number", chunk.page_start)
            for raw in str(seg.get("text", "")).splitlines():
                line = raw.strip()
                if (
                    not line
                    or _PAGE_NUMBER.fullmatch(line)
                    or _MODULE.match(line)
                    or _BULLET.match(line)
                ):
                    continue
                pages_by_line.setdefault(line.casefold(), set()).add(page_num)
    return {line for line, pages in pages_by_line.items() if len(pages) >= 2}


def _is_noise_line(line: str, repeated: set[str]) -> bool:
    cleaned = line.strip()
    if not cleaned or _PAGE_NUMBER.fullmatch(cleaned):
        return True
    if _MODULE.match(cleaned) or _BULLET.match(cleaned):
        return False
    return cleaned.casefold() in repeated or bool(_FOOTER_BOILERPLATE.match(cleaned))


def extract_topics(chunks: Sequence[ChunkRecord]) -> list[tuple[str | None, str]]:
    topics: dict[tuple[str | None, str], tuple[str | None, str]] = {}
    module: str | None = None
    module_has_topics = False
    repeated = _repeated_lines(chunks)

    def add(text: str) -> None:
        topic = _clean_topic(text)[:160].rstrip()
        if topic and any(char.isalnum() for char in topic):
            key = (module.casefold() if module else None, topic.casefold())
            topics.setdefault(key, (module, topic))

    for chunk in chunks:
        filtered_lines = [
            cleaned
            for raw in chunk.text.splitlines()
            if not _is_noise_line(cleaned := raw.strip(), repeated)
        ]
        has_module_heading = any(_MODULE.match(line) for line in filtered_lines)
        found_structure = False
        heading = chunk.section_heading.strip() if chunk.section_heading else ""
        safe_heading = heading if heading and not _is_noise_line(heading, repeated) else None
        if not module and not has_module_heading and safe_heading and _MODULE.match(safe_heading):
            module = _clean_topic(safe_heading)
        for line in filtered_lines:
            if _MODULE.match(line):
                next_module = _clean_topic(line)
                if next_module != module:
                    if module and not module_has_topics:
                        add(_MODULE.sub("", module) or module)
                    module = next_module
                    module_has_topics = False
                found_structure = True
                continue
            bullet = _BULLET.match(line)
            if not bullet and not module and not _CLAUSE.search(line):
                continue
            if not bullet and has_module_heading and not found_structure:
                continue
            found_structure = True
            module_has_topics = module is not None
            for clause in _CLAUSE.split(line[bullet.end():] if bullet else line):
                add(re.sub(r"^and\s+", "", clause.strip(), flags=re.IGNORECASE))
                if len(topics) >= MAX_TOPICS:
                    return list(topics.values())[:MAX_TOPICS]
        if not found_structure:
            filtered_text = "\n".join(filtered_lines).strip()
            first_sentence = (
                re.split(r"(?<=[.!?])\s+|\n", filtered_text, maxsplit=1)[0]
                if filtered_text
                else ""
            )
            fallback = safe_heading or first_sentence
            if fallback:
                add(fallback)
    if module and not module_has_topics:
        add(_MODULE.sub("", module) or module)
    return list(topics.values())[:MAX_TOPICS]


# Keep source offsets for excerpts and normalize only unambiguous expansions.
_TERM = re.compile(
    r"\b(?P<fifo>first[-‐‑–\s]+in,?[-‐‑–\s]+first[-‐‑–\s]+out)\b|"
    r"\b(?P<lru>least[-‐‑–\s]+recently[-‐‑–\s]+used)\b|" + _WORD.pattern,
    re.IGNORECASE,
)


def _terms(text: str) -> set[str]:
    words = {m.lastgroup or m[0].casefold() for m in _TERM.finditer(text) if len(m[0]) > 1}
    return words - _STOPWORDS


# Strip exam numbering separately so subparts like "(iii)" add no topic context.
_EXAM_PREFIX = re.compile(
    r"^(?:q(?:uestion)?(?=\d|\W|$)\.?\s*\d*\s*[.):\-]*\s*)?"
    r"(?:\(?\s*(?:[a-z]|[ivxlcdm]{2,6}|\d+)\s*[.)]\s*|\d+\s+(?=\())*",
    re.IGNORECASE,
)
# Match commands at a clause boundary. A verb in prose ("examples explain ...")
# or a conditional clause (", when memory fills ...") is not an exam instruction.
_PROMPT = re.compile(
    r"\A(?:what|why|how|when|which|consider|assume|suppose)\b|"
    r"(?:^|[,:;–—]\s*|^(?:with|using)\s+[^,]*?\b(?:examples?|diagrams?|figures?)\s+)"
    r"(?:(?:briefly|clearly|critically)\s+)?"
    r"(?:explain|define|describe|discuss|compare|differentiate|illustrate|state|list|"
    r"write(?!\s+(?:operations?|requests?|accesses|cycles?|buffers?)\b)|"
    r"give|show|prove|calculate|find|evaluate|justify)\b",
    re.IGNORECASE | re.MULTILINE,
)

_REFERENCE = re.compile(
    r"(?:^|[:;–—]\s*)(?:see|refer\s+to|consult|read\s+(?:chapter|section|page))\b",
    re.IGNORECASE,
)
_ANSWER = re.compile(r"^(?:ans(?:wer)?|solution)\b[.:\-]?", re.IGNORECASE)
# A policy expansion can also be the object of the eviction rule. In
# "LRU evicts the least recently used page" normalization leaves just one verb.
_EVICTION_RULE = re.compile(
    r"\b(?:evicts?|removes?|replaces?)\s+(?:the\s+)?least[-‐‑–\s]+recently[-‐‑–\s]+used\b",
    re.IGNORECASE,
)
_NO_COVERAGE = re.compile(
    r"\b(?:not|never)\s+(?:discussed|covered|explained|taught|included)\b", re.IGNORECASE,
)
_HEADING_TERMS = {
    "algorithm", "algorithms", "example", "examples", "definition", "applications",
    "advantages", "disadvantages", "types", "properties", "notes", "summary",
}


def _heading(line: str) -> bool:
    if _MODULE.match(line) or line.isupper() or line.endswith(":"):
        return True
    words = _WORD.findall(line)
    return bool(words) and not line.endswith((".", "?", "!")) and all(
        word[0].isupper() or word in {"and", "or", "of", "in", "the", "for", "to", "with"}
        for word in words
    )


def _without_numbering(line: str) -> str:
    return _EXAM_PREFIX.sub("", _BULLET.sub("", line))


def _continues(previous: str, line: str, terms: set[str]) -> bool:
    """Keep independent answers, numbered items and references out of a wrapped prompt."""
    if not line or previous.endswith((".", "!", "?")) or _without_numbering(line) != line:
        return False
    if _MODULE.match(line) or _ANSWER.match(line) or _REFERENCE.match(line):
        return False
    previous = _without_numbering(previous)
    before = _terms(previous)
    after = _terms(line)
    prompt = _PROMPT.search(previous)
    if terms <= after and not prompt and not previous.endswith(","):
        return False
    if before & terms and terms - before and terms <= (before | after):
        # A line ending in an acronym can be the start of the topic itself.
        return True
    if terms and terms <= before:
        # A repeated subject starts a fresh statement, including an unlabelled answer.
        if terms <= after or len(after & terms) >= 2:
            return False
        if _PROMPT.search(line):
            return True
    if prompt or previous.endswith(","):
        return True
    if previous.endswith(":") or _REFERENCE.match(previous):
        return False
    return line[0].islower() and (before == terms or not _heading(previous))


def _statements(text: str, terms: set[str]) -> Iterator[str]:
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if pending:
            if _continues(pending, line, terms):
                # Preserve line starts for instructions following the topic.
                line = pending + "\n" + line
            else:
                yield pending
        # Do not split the exam prefix in "Q. 1 (a) Explain ...".
        prefix_len = len(line) - len(_without_numbering(line))
        parts = re.split(r"(?<=[.!?])\s+", line[prefix_len:])
        parts[0] = line[:prefix_len] + parts[0]
        yield from parts[:-1]
        pending = parts[-1]
    if pending:
        yield pending


@dataclass(frozen=True)
class _Evidence:
    overlap: float = 0.0
    kind: str = "mention"
    excerpt: str = ""

    @property
    def priority(self) -> tuple[bool, float, bool]:
        return self.kind == "explanation", self.overlap, self.kind == "question"


def _supporting_excerpt(statement: str, matches: set[str]) -> str:
    text = " ".join(statement.split())
    if len(text) <= 320:
        return text
    # Place the window around the first occurrence of the last missing topic term.
    remaining = matches.copy()
    for word in _TERM.finditer(text):
        remaining.discard(word.lastgroup or word[0].casefold())
        if not remaining:
            start = max(0, min(word.end() - 160, len(text) - 320))
            return text[start:start + 320].strip()
    return text[:320].rstrip()


def _passage_evidence(text: str, terms: set[str]) -> _Evidence:
    best = _Evidence()
    for statement in _statements(text, terms):
        line = _without_numbering(statement)
        words = _terms(line)
        matches = terms & words
        if not matches:
            continue
        context = words - terms
        if "?" in line or _PROMPT.search(line):
            kind = "question"
        elif (
            _REFERENCE.search(line) or _NO_COVERAGE.search(line)
            or context <= _HEADING_TERMS or _heading(line)
        ):
            kind = "mention"
        elif matches == terms and (len(context) >= 2 or _EVICTION_RULE.search(line)):
            # Shared terms such as "page replacement" cannot establish FIFO from LRU.
            kind = "explanation"
        else:
            kind = "mention"
        candidate = _Evidence(len(matches) / len(terms), kind, _supporting_excerpt(statement, matches))
        if candidate.priority > best.priority:
            best = candidate
    return best


def _topic_citation(
    chunk: FusedChunk, doc_type: DocType, best: dict[str, Any] | None, match: _Evidence,
) -> dict[str, Any]:
    citation = chunk_citation(chunk)
    if best is not None:
        page_num = best.get("page_number")
        if isinstance(page_num, int) and page_num >= 1:
            citation["page_start"] = page_num
            citation["page_end"] = page_num
        method = best.get("extraction_method")
        if isinstance(method, ExtractionMethod):
            citation["extraction_method"] = method.value
        elif isinstance(method, str) and method:
            citation["extraction_method"] = method
    text = str(best.get("text", "")) if best is not None else chunk.text
    excerpt = " ".join(text.split())
    if len(excerpt) > 320 and match.excerpt:
        excerpt = match.excerpt
    if excerpt:
        citation["excerpt"] = excerpt[:320].rstrip()
    return {**citation, "doc_type": doc_type.value, "evidence_kind": match.kind}


def _topic_result(
    module: str | None, topic: str, chunks: Sequence[FusedChunk],
    doc_types: dict[UUID, DocType], rrf_k: int,
) -> dict[str, Any]:
    terms = _terms(topic)
    max_rrf = 2 / (rrf_k + 1)
    evidence = []
    for chunk in chunks:
        segments = chunk.page_segments_json
        if len(segments) > 1:
            match, segment = max(
                ((_passage_evidence(str(seg.get("text", "")), terms), seg) for seg in segments),
                key=lambda item: item[0].priority,
            )
        else:
            match = _passage_evidence(chunk.text, terms)
            segment = None
        overlap = match.overlap
        rank_score = min(1.0, chunk.rrf_score / max_rrf)
        # The strongest matching chunk sets coverage. Rank alone cannot imply coverage.
        score = 0.35 * rank_score + 0.65 * overlap if overlap else 0.2 * rank_score
        # A close paraphrase merits review even without matching words.
        # Keep semantic-only evidence provisional until evaluated.
        if terms and chunk.dense_rank is not None and (chunk.dense_similarity or 0) >= 0.8:
            score = max(score, 0.4)
        if match.kind != "explanation":
            score = min(score, 0.4)
        evidence.append((round(score, 6), chunk, segment if overlap else None, match))

    evidence.sort(key=lambda item: item[0], reverse=True)
    score = evidence[0][0] if evidence else 0.0
    status = "covered" if score >= 0.55 else "weak" if score >= 0.25 else "missing"
    citations = [
        _topic_citation(chunk, doc_types[chunk.source_id], segment, match)
        for candidate_score, chunk, segment, match in evidence[:2] if candidate_score >= 0.25
    ]
    return {
        "module": module, "topic": topic, "status": status,
        "coverage_score": score, "citations": citations,
    }


class CurriculumAuditService:
    def __init__(
        self, *, store: Phase1Store, retrieval_service: HybridRetrievalService, rrf_k: int,
    ) -> None:
        self._store = store
        self._retrieval = retrieval_service
        self._rrf_k = rrf_k

    async def start_audit(
        self, workspace_id: UUID, owner_id: str, *, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], background_tasks: AuditBackgroundTasks,
    ) -> CurriculumAuditRecord:
        workspace = await self._store.get_workspace(workspace_id, owner_id, allow_demo=True)
        if workspace is None:
            raise AppError(
                status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found.",
            )
        if workspace.is_demo:
            raise AppError(
                status_code=403, code="DEMO_READ_ONLY", message="Demo workspace is read-only.",
            )
        syllabus = await self._store.get_source(
            workspace_id, syllabus_source_id, owner_id, allow_demo=False,
        )
        if syllabus is None or syllabus.status != SourceStatus.READY or syllabus.doc_type != DocType.SYLLABUS:
            raise AppError(
                status_code=422, code="INVALID_SYLLABUS_SOURCE",
                message="Select a ready syllabus source.",
            )
        comparisons = list(dict.fromkeys(comparison_source_ids))
        await self._comparison_types(workspace_id, owner_id, comparisons, allow_demo=False)
        audit = await self._store.create_curriculum_audit(
            workspace_id, owner_id, syllabus_source_id=syllabus_source_id,
            comparison_source_ids=comparisons, algorithm_version=ALGORITHM_VERSION,
        )
        background_tasks.add_task(self.run_audit, audit.id, workspace_id, owner_id)
        return audit

    async def _comparison_types(
        self, workspace_id: UUID, owner_id: str, comparison_source_ids: list[UUID], *,
        allow_demo: bool,
    ) -> dict[UUID, DocType]:
        sources = await self._store.list_sources(workspace_id, owner_id, allow_demo=allow_demo)
        types = {
            source.id: source.doc_type for source in sources
            if source.status == SourceStatus.READY and source.doc_type in COMPARISON_TYPES
        }
        if not comparison_source_ids or not set(comparison_source_ids).issubset(types):
            raise AppError(
                status_code=422, code="INVALID_COMPARISON_SOURCES",
                message="Select one or more ready lecture notes or PYQ sources.",
            )
        return {source_id: types[source_id] for source_id in comparison_source_ids}

    async def analyze(
        self, workspace_id: UUID, owner_id: str, syllabus_source_id: UUID,
        comparison_source_ids: list[UUID], *, allow_demo: bool,
        audit_id: UUID | None = None,
    ) -> dict[str, Any]:
        syllabus = await self._store.list_source_chunks(
            workspace_id, syllabus_source_id, owner_id, allow_demo=allow_demo,
        )
        doc_types = await self._comparison_types(
            workspace_id, owner_id, comparison_source_ids, allow_demo=allow_demo,
        )
        topics = []
        for module, topic in extract_topics(syllabus):
            result = await self._retrieval.retrieve(
                workspace_id=workspace_id, owner_id=owner_id, query=topic,
                selected_source_ids=comparison_source_ids, allow_demo=allow_demo, include_trace=False,
            )
            chunks = [
                chunk for chunk in result.chunks if chunk.source_id in doc_types
                and (chunk.workspace_id, chunk.owner_id) == (workspace_id, owner_id)
            ]
            topics.append(_topic_result(module, topic, chunks, doc_types, self._rrf_k))
            if audit_id is not None and not await self._store.touch_curriculum_audit(
                audit_id, workspace_id, owner_id
            ):
                break
        return {"topics": topics}

    async def run_audit(self, audit_id: UUID, workspace_id: UUID, owner_id: str) -> None:
        try:
            audit = await self._store.get_curriculum_audit(
                workspace_id, audit_id, owner_id, allow_demo=False,
            )
            if audit is None or audit.status != "processing":
                return
            result = await self.analyze(
                workspace_id, owner_id, audit.syllabus_source_id,
                audit.comparison_source_ids, allow_demo=False,
                audit_id=audit_id,
            )
            await self._store.update_curriculum_audit(
                audit_id, workspace_id, owner_id, status="ready", result_json=result,
            )
        except Exception:
            logger.exception("Curriculum audit %s failed", audit_id)
            await self._store.update_curriculum_audit(
                audit_id, workspace_id, owner_id, status="failed", error_code="AUDIT_FAILED",
                error_message="Curriculum audit could not finish. Please run it again.",
            )
