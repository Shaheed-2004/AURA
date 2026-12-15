from __future__ import annotations

import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import DEMO_WORKSPACE_ID
from app.main import create_app
from app.providers.gemini_provider import GeminiLLMProvider
from app.providers.protocol import LLMProviderError, WebCitation
from app.providers.router import FailoverLLMRouter
from app.providers.web_search import TavilyWebSearchProvider
from app.services.qa_service import QAService
from tests.test_phase1_workspaces_auth import _make_auth_app, _token
from tests.test_phase2_hybrid_retrieval import QUERY_VECTOR, _add_source
from tests.test_phase3_providers_and_failover import Provider

_DEMO = f"/api/workspaces/{DEMO_WORKSPACE_ID}/questions"
_IN_SCOPE = "Explain Belady anomaly in FIFO"
_OUT_OF_SCOPE = "What Kubernetes autoscaling policies are covered?"


def _frames(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text.endswith("\n\n")
    request_id = response.headers["x-request-id"]
    assert str(UUID(request_id)) == request_id
    frames = []
    for frame in response.text[:-2].split("\n\n"):
        name, payload = frame.splitlines()
        assert name.startswith("event: ") and payload.startswith("data: ")
        data = json.loads(payload.removeprefix("data: "))
        assert data["request_id"] == request_id
        frames.append((name.removeprefix("event: "), data))
    return frames


def _payload(frames, name):
    return next(data for event, data in frames if event == name)


@pytest.fixture
async def owned():
    app, key, issuer, audience = _make_auth_app()
    store = app.state.phase1_store
    alice = await store.create_workspace("alice", "Operating Systems")
    bob = await store.create_workspace("bob", "Private")
    source = await _add_source(
        store,
        alice,
        "FIFO.pdf",
        texts=["Belady anomaly occurs when more page frames increase page faults under FIFO."],
        vectors=[QUERY_VECTOR],
    )
    other = await _add_source(
        store,
        alice,
        "Other.pdf",
        texts=["A syllabus for sorting algorithms."],
        vectors=[QUERY_VECTOR],
    )
    foreign = await _add_source(
        store,
        bob,
        "Private.pdf",
        texts=["Private notes about Kubernetes."],
        vectors=[QUERY_VECTOR],
    )
    headers = {"Authorization": f"Bearer {_token(key, issuer, audience, 'alice')}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as client:
        yield app, client, alice, bob, source, other, foreign


async def test_offline_demo_stream_and_zero_token_abstention(monkeypatch, offline_settings) -> None:
    async def deny_network(*args, **kwargs):
        raise AssertionError("Offline demo attempted an external HTTP request")

    async def local_send(self, request, **kwargs):
        assert request.url.host == "testserver"
        return await original_send(self, request, **kwargs)

    original_send = httpx.AsyncClient.send
    monkeypatch.setattr(httpx.AsyncClient, "send", local_send)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", deny_network)
    settings = offline_settings.model_copy(
        update={
            "neon_auth_jwks_url": "https://auth.example.test/jwks",
            "web_search_provider": "tavily",
        }
    )
    app = create_app(settings=settings)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        grounded = _frames(await client.post(_DEMO, json={"question": _IN_SCOPE}))
        events = [name for name, _ in grounded]
        assert events[:2] == ["status", "status"]
        assert events[-3:] == ["citations", "retrieval_trace", "done"]
        assert all(name == "token" for name in events[2:-3])
        answer = "".join(data["text"] for name, data in grounded if name == "token")
        assert "page frames increases page faults under FIFO" in answer
        assert _payload(grounded, "citations")["items"]
        done = _payload(grounded, "done")
        assert done["grounding_mode"] == "sources" and done["abstained"] is False
        assert all(
            done[key] is None
            for key in (
                "conversation_id",
                "user_message_id",
                "assistant_message_id",
            )
        )
        abstained = _frames(await client.post(_DEMO, json={"question": _OUT_OF_SCOPE}))
        assert [name for name, _ in abstained] == [
            "status",
            "abstained",
            "citations",
            "retrieval_trace",
            "done",
        ]
        assert _payload(abstained, "citations")["items"] == []
        assert _payload(abstained, "done")["abstained"] is True
    assert app.state.web_search_provider is None
    assert app.state.phase1_store._messages == {}


async def test_persistent_multiturn_and_selection(owned) -> None:
    _, client, workspace, bob, source, other, foreign = owned
    base = f"/api/workspaces/{workspace.id}"
    response = await client.post(
        base + "/questions",
        json={
            "question": "  " + _IN_SCOPE,
            "selected_source_ids": [str(source)],
            "preferred_provider": "gemini",
        },
    )
    first = _frames(response)
    done = _payload(first, "done")
    conversation_id = done["conversation_id"]
    assert UUID(conversation_id)
    assert [name for name, _ in first][-2:] == ["status", "done"]
    assert first[-2][1]["stage"] == "saving"
    assert {item["source_id"] for item in _payload(first, "citations")["items"]} == {str(source)}

    second = _frames(
        await client.post(
            base + "/questions",
            json={
                "question": "Why does it happen?",
                "conversation_id": conversation_id,
            },
        )
    )
    assert second[0][1]["stage"] == "rewriting"
    assert _payload(second, "done")["conversation_id"] == conversation_id
    convo = base + f"/conversations/{conversation_id}"
    assert (await client.get(convo)).json()["title"] == _IN_SCOPE
    history = (await client.get(convo + "/messages")).json()["items"]
    assert len(history) == 4
    assert [item["id"] for item in history[:2]] == [
        done["user_message_id"],
        done["assistant_message_id"],
    ]
    assert history[0]["original_question"] == history[0]["rewritten_question"] == _IN_SCOPE
    assert history[1]["citations_json"] == _payload(first, "citations")["items"]
    assert history[1]["retrieval_trace_json"] == _payload(first, "retrieval_trace")["items"]
    assert history[2]["original_question"] == "Why does it happen?"
    assert _IN_SCOPE in history[2]["rewritten_question"]

    bad = await client.post(
        base + "/questions",
        json={
            "question": _IN_SCOPE,
            "selected_source_ids": [str(foreign)],
        },
    )
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "INVALID_SOURCE_SELECTION")
    bad = await client.post(f"/api/workspaces/{bob.id}/questions", json={"question": _IN_SCOPE})
    assert (bad.status_code, bad.json()["error"]["code"]) == (404, "WORKSPACE_NOT_FOUND")
    bad = await client.post(
        base + "/questions",
        json={
            "question": _IN_SCOPE,
            "conversation_id": str(uuid4()),
        },
    )
    assert (bad.status_code, bad.json()["error"]["code"]) == (404, "CONVERSATION_NOT_FOUND")

    limited = _frames(
        await client.post(
            base + "/questions",
            json={
                "question": _IN_SCOPE,
                "selected_source_ids": [str(other)],
                "allow_web_search": True,
            },
        )
    )
    assert _payload(limited, "done")["grounding_mode"] == "abstained"
    assert all(name != "token" for name, _ in limited)
    messages = (
        await client.get(
            base + f"/conversations/{_payload(limited, 'done')['conversation_id']}/messages"
        )
    ).json()["items"]
    assert messages[-1]["abstained"] is True


async def test_demo_pre_stream_validation_and_ip_rate_limit(offline_settings) -> None:
    settings = offline_settings.model_copy(update={"rate_limit_ip_per_minute": 6})
    app = create_app(settings=settings)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for payload, status, code in [
            ({"conversation_id": str(uuid4())}, 422, "DEMO_NON_PERSISTENT_CHAT"),
            ({"allow_web_search": True}, 403, "DEMO_WEB_SEARCH_FORBIDDEN"),
            ({"preferred_provider": "groq"}, 403, "DEMO_READ_ONLY"),
            ({"preferred_provider": "random-model"}, 422, "VALIDATION_ERROR"),
            ({"model": "random-model"}, 422, "VALIDATION_ERROR"),
            ({"question": "  "}, 422, "VALIDATION_ERROR"),
        ]:
            response = await client.post(_DEMO, json={"question": _IN_SCOPE, **payload})
            assert response.status_code == status
            assert response.json()["error"]["code"] == code
        throttled = await client.post(_DEMO, json={"question": _IN_SCOPE})
        assert throttled.status_code == 429
        assert throttled.json()["error"]["code"] == "RATE_LIMITED"
        assert int(throttled.headers["retry-after"]) > 0


def _mock_live_service(app, router, web=None):
    return QAService(
        store=app.state.phase1_store,
        retrieval_service=app.state.retrieval_service,
        settings=app.state.settings.model_copy(update={"offline_demo_mode": False}),
        llm_router=router,
        web_search_provider=web,
    )


async def test_web_fallback_after_retrieval_only_and_persists_source_abstention(owned) -> None:
    app, client, workspace, _, source, _, _ = owned

    class Web:
        def __init__(self):
            self.calls = []

        async def stream_web_grounded(self, **kwargs):
            self.calls.append(kwargs["question"])
            yield "Web answer", []
            yield None, [WebCitation("Web reference", "https://example.test/answer")]

    web = Web()
    primary = Provider("groq", ["Answer from PDF [1]"])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(primary), web)
    base = f"/api/workspaces/{workspace.id}"
    request = {
        "question": _IN_SCOPE,
        "selected_source_ids": [str(source)],
        "allow_web_search": True,
    }
    answer = _frames(await client.post(base + "/questions", json=request))
    assert _payload(answer, "done")["grounding_mode"] == "sources"
    assert web.calls == []

    request["question"] = _OUT_OF_SCOPE
    # The offline embedding is real and low-similarity here. Use only the uploaded
    # source, whose text has no matching terms, to exercise abstention with a trace.
    fallback = _frames(await client.post(base + "/questions", json=request))
    assert [name for name, _ in fallback] == [
        "status",
        "status",
        "token",
        "citations",
        "web_citations",
        "retrieval_trace",
        "status",
        "done",
    ]
    assert web.calls == [_OUT_OF_SCOPE]
    assert _payload(fallback, "citations")["items"] == []
    assert _payload(fallback, "web_citations")["items"] == [
        {"title": "Web reference", "url": "https://example.test/answer"}
    ]
    done = _payload(fallback, "done")
    assert done["abstained"] is True and done["grounding_mode"] == "web_fallback"
    path = f"{base}/conversations/{done['conversation_id']}/messages"
    messages = (await client.get(path)).json()["items"]
    assert messages[-1]["abstained"] is True
    assert messages[-1]["grounding_mode"] == "web_fallback"
    assert messages[-1]["content"] == "Web answer"
    assert messages[-1]["citations_json"] == []
    assert messages[-1]["web_citations_json"] == [
        {"title": "Web reference", "url": "https://example.test/answer"}
    ]
    assert messages[-1]["retrieval_trace_json"] == _payload(fallback, "retrieval_trace")["items"]


async def test_midstream_error_closes_without_saving_or_fallback(owned) -> None:
    app, client, workspace, _, _, _, _ = owned
    primary = Provider("groq", ["first", LLMProviderError("PROVIDER_UNAVAILABLE", retryable=True)])
    secondary = Provider("gemini", ["duplicate"])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(primary, secondary))
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(await client.post(base + "/questions", json={"question": _IN_SCOPE}))
    assert [name for name, _ in frames] == ["status", "status", "token", "error"]
    assert frames[-1][1]["code"] == "PROVIDER_UNAVAILABLE" and frames[-1][1]["retryable"]
    assert primary.closed and secondary.calls == 0
    assert (await client.get(base + "/conversations")).json() == {"items": []}


async def test_disconnection_and_task_cancel_close_upstream_without_persisting(owned) -> None:
    app, _, workspace, _, _, _, _ = owned
    reading = asyncio.Event()
    closed = asyncio.Event()

    class StreamingProvider:
        name = "groq"

        async def stream(self, messages, **kwargs):
            try:
                yield "first"
                reading.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    service = _mock_live_service(app, FailoverLLMRouter(StreamingProvider()))
    prepared = await service.prepare_question(
        workspace_id=workspace.id,
        owner_id="alice",
        question=_IN_SCOPE,
    )

    async def connected():
        return False

    async def consume():
        async for _ in service.stream_answer(
            prepared,
            request_id=str(uuid4()),
            is_disconnected=connected,
        ):
            continue

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert await app.state.phase1_store.list_conversations(workspace.id, "alice") == []

    provider = Provider("groq", ["first", "second"])
    service = _mock_live_service(app, FailoverLLMRouter(provider))
    disconnected = False

    async def dropped():
        return disconnected

    frames = []
    async for frame in service.stream_answer(
        prepared,
        request_id=str(uuid4()),
        is_disconnected=dropped,
    ):
        frames.append(frame)
        disconnected = frame.startswith("event: token")
    assert len(frames) == 3 and frames[-1].startswith("event: token")
    assert provider.closed
    assert await app.state.phase1_store.list_conversations(workspace.id, "alice") == []


async def test_gemini_eof_without_finish_reason_does_not_failover_or_persist(owned) -> None:
    app, client, workspace, _, _, _, _ = owned

    def gemini_eof_handler(request):
        frame = json.dumps({"candidates": [{"content": {"parts": [{"text": "Partial text"}]}}]})
        return httpx.Response(200, content=f"data: {frame}\n\n")

    gemini = GeminiLLMProvider(
        api_key="mock-key",
        model="gemini-4-hydrogen",
        transport=httpx.MockTransport(gemini_eof_handler),
    )
    fallback = Provider("groq", ["Duplicate fallback"])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(gemini, fallback))
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(await client.post(base + "/questions", json={"question": _IN_SCOPE}))
    assert [name for name, _ in frames] == ["status", "status", "token", "error"]
    assert frames[-1][1]["code"] == "PROVIDER_UNAVAILABLE"
    assert frames[-1][1]["retryable"] is True
    assert fallback.calls == 0
    assert (await client.get(base + "/conversations")).json() == {"items": []}


async def test_streamed_line_reference_uses_only_the_retrieved_excerpt(owned) -> None:
    app, client, workspace, _, source, _, _ = owned
    primary = Provider("groq", ["Claim【", "1†L99-", "L100】. More【1†L2】"])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(primary))
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(
        await client.post(
            base + "/questions",
            json={"question": _IN_SCOPE, "selected_source_ids": [str(source)]},
        )
    )
    assert frames[-1][0] == "done"
    assert "".join(data["text"] for name, data in frames if name == "token") == "Claim[1]. More[1]"
    citation, = _payload(frames, "citations")["items"]
    assert citation["source_id"] == str(source)
    assert citation["page_start"] != 99


async def test_plain_bracket_reference_survives_streaming_and_history(owned) -> None:
    app, client, workspace, _, source, _, _ = owned
    provider = Provider("groq", ["23 tasks【", "1", "】."])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(provider))
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(
        await client.post(
            base + "/questions",
            json={"question": _IN_SCOPE, "selected_source_ids": [str(source)]},
        )
    )
    assert frames[-1][0] == "done"
    assert "".join(data["text"] for name, data in frames if name == "token") == "23 tasks[1]."
    conversation = frames[-1][1]["conversation_id"]
    messages = (await client.get(f"{base}/conversations/{conversation}/messages")).json()["items"]
    assert messages[-1]["content"] == "23 tasks[1]."
    assert messages[-1]["citations_json"][0]["source_id"] == str(source)


async def test_grounded_answer_with_zero_valid_citations_errors_without_persisting(owned) -> None:
    app, client, workspace, _, source, _, _ = owned
    primary = Provider("groq", ["Claim [99].【99】【99†L1-L2】【1†invalid】"])
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(primary))
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(
        await client.post(
            base + "/questions",
            json={"question": _IN_SCOPE, "selected_source_ids": [str(source)]},
        )
    )
    assert [name for name, _ in frames] == ["status", "status", "token", "error"]
    assert frames[-1][1]["code"] == "CITATION_VALIDATION_FAILED"
    assert frames[-1][1]["retryable"] is True
    assert (await client.get(base + "/conversations")).json() == {"items": []}


async def test_deselected_source_material_never_leaks_into_followup_provider_calls(owned) -> None:
    app, client, workspace, _, source_a, source_b, _ = owned
    await _add_source_chunk_for_b(app.state.phase1_store, workspace, source_b)

    class RecordingProvider:
        name = "groq"

        def __init__(self) -> None:
            self.complete_calls = []
            self.stream_calls = []
            self.turn = 0

        async def complete(self, messages, **kwargs):
            self.complete_calls.append(list(messages))
            return "Compare sorting algorithms with LRU"

        async def stream(self, messages, **kwargs):
            self.stream_calls.append(list(messages))
            self.turn += 1
            if self.turn == 1:
                yield "PDF_A_UNIQUE_SECRET_ANSWER [1]."
            else:
                yield "Sorting algorithms from PDF B [1]."

    recorder = RecordingProvider()
    app.state.qa_service = _mock_live_service(app, FailoverLLMRouter(recorder))
    base = f"/api/workspaces/{workspace.id}"

    turn1 = _frames(
        await client.post(
            base + "/questions",
            json={"question": _IN_SCOPE, "selected_source_ids": [str(source_a)]},
        )
    )
    conv_id = _payload(turn1, "done")["conversation_id"]

    turn2 = _frames(
        await client.post(
            base + "/questions",
            json={
                "question": "Compare it with LRU",
                "conversation_id": conv_id,
                "selected_source_ids": [str(source_b)],
            },
        )
    )
    assert _payload(turn2, "done")["grounding_mode"] == "sources"
    assert len(recorder.complete_calls) == 1
    assert len(recorder.stream_calls) == 2

    rewrite_payload_text = "\n".join(m.content for m in recorder.complete_calls[0])
    answer_payload_text = "\n".join(m.content for m in recorder.stream_calls[1])
    assert "PDF_A_UNIQUE_SECRET_ANSWER" not in rewrite_payload_text
    assert "PDF_A_UNIQUE_SECRET_ANSWER" not in answer_payload_text
    assert "Belady anomaly occurs" not in answer_payload_text


async def _add_source_chunk_for_b(store, workspace, source_b) -> None:
    from app.db.models import ChunkContentType, ExtractionMethod, SourceStatus
    from app.repositories.protocols import ChunkCreate

    await store.replace_source_chunks(
        source_b,
        workspace.id,
        workspace.owner_id,
        [
            ChunkCreate(
                ordinal=0,
                text="Sorting algorithms and LRU replacement notes.",
                section_heading=None,
                content_type=ChunkContentType.TEXT,
                page_start=1,
                page_end=1,
                page_segments_json=[],
                extraction_method=ExtractionMethod.EMBEDDED,
                content_sha256="b" * 64,
                embedding=QUERY_VECTOR,
            )
        ],
        expected_attempt=1,
        expected_status=SourceStatus.READY,
    )


async def test_signed_in_visitor_on_demo_questions_is_ip_rate_limited() -> None:
    app, key, issuer, audience = _make_auth_app()
    app.state.settings.rate_limit_ip_per_minute = 1
    app.state.settings.rate_limit_user_per_minute = 20
    headers = {"Authorization": f"Bearer {_token(key, issuer, audience, 'alice')}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as client:
        first = await client.post(_DEMO, json={"question": _IN_SCOPE})
        assert first.status_code == 200
        second = await client.post(_DEMO, json={"question": _IN_SCOPE})
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "RATE_LIMITED"
        assert int(second.headers["Retry-After"]) >= 1


async def test_unauthenticated_question_outside_demo_returns_401() -> None:
    app, _, _, _ = _make_auth_app()
    non_demo_ws = uuid4()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        res = await client.post(
            f"/api/workspaces/{non_demo_ws}/questions",
            json={"question": _IN_SCOPE},
        )
        assert res.status_code == 401
        assert res.json()["error"]["code"] == "AUTH_REQUIRED"


async def test_tavily_web_fallback_persists_only_cited_web_attribution(owned) -> None:
    app, client, workspace, _, source, _, _ = owned

    def tavily_handler(request):
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Cited Source",
                        "url": "https://example.test/cited",
                        "content": "Kubernetes HPA scales pods based on CPU metrics.",
                    },
                    {
                        "title": "Uncited Source",
                        "url": "https://example.test/uncited",
                        "content": "Other unused web snippet.",
                    },
                ]
            },
        )

    web_llm = Provider("groq", ["Kubernetes HPA uses CPU metrics [1]."])
    tavily = TavilyWebSearchProvider(
        api_key="mock-tavily-key",
        llm_router=FailoverLLMRouter(web_llm),
        transport=httpx.MockTransport(tavily_handler),
    )
    app.state.qa_service = _mock_live_service(
        app, FailoverLLMRouter(Provider("groq", ["Unused"])), tavily
    )
    base = f"/api/workspaces/{workspace.id}"
    frames = _frames(
        await client.post(
            base + "/questions",
            json={
                "question": _OUT_OF_SCOPE,
                "selected_source_ids": [str(source)],
                "allow_web_search": True,
            },
        )
    )
    done = _payload(frames, "done")
    assert done["grounding_mode"] == "web_fallback"
    assert done["abstained"] is True
    assert _payload(frames, "web_citations")["items"] == [
        {"title": "Cited Source", "url": "https://example.test/cited"}
    ]
    messages = (
        await client.get(f"{base}/conversations/{done['conversation_id']}/messages")
    ).json()["items"]
    assert messages[-1]["abstained"] is True
    assert messages[-1]["grounding_mode"] == "web_fallback"
    assert messages[-1]["citations_json"] == []
    assert messages[-1]["web_citations_json"] == [
        {"title": "Cited Source", "url": "https://example.test/cited"}
    ]
