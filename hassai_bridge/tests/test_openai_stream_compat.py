"""OpenAI-compatible SSE output for /v1/chat/completions (e.g. HA Assist)."""

from __future__ import annotations

import asyncio
import json

import pytest
from starlette.requests import Request


def _make_request(body: dict) -> Request:
    async def receive():
        return {
            "type": "http.request",
            "body": json.dumps(body).encode("utf-8"),
            "more_body": False,
        }

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [],
        "query_string": b"",
    }
    return Request(scope, receive)


def test_finish_delta_is_openai_compatible():
    from routers import chat as chat_mod

    line = chat_mod._sse_finish_delta("stop")
    assert line.startswith("data: ")
    payload = json.loads(line[6:])
    assert payload["object"] == "chat.completion.chunk"
    assert payload["choices"][0]["delta"] == {}
    assert payload["choices"][0]["finish_reason"] == "stop"


def test_visible_stream_reply_strips_search_markers():
    from routers import chat as chat_mod

    raw = "Gata.\n<<SEARCH:foo>>"
    cleaned = chat_mod._visible_stream_reply(raw)
    assert cleaned == "Gata."


@pytest.fixture()
def route_env(monkeypatch, tmp_path):
    from core import database as core_db
    from routers import chat as chat_mod
    import database as db_mod

    core_db.close_all_connections()
    db_path = tmp_path / "hassai.db"
    monkeypatch.setattr(core_db, "DB_PATH", db_path)
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    core_db.init_db()

    active = {
        "id": "p1",
        "name": "MockProvider",
        "type": "openai",
        "model": "mock-model",
        "base_url": "http://mock.local/v1",
        "api_key": "x",
        "timeout": 30,
    }
    cfg = {
        "language": "en",
        "system_prompt": "You are HASSAI.",
        "thinking": {},
        "memory": {"enabled": False, "auto_extract": False},
        "background_tasks": {"enabled": False},
        "searxng": {"enabled": False},
    }

    async def fake_stream(*args, **kwargs):
        yield 'data: {"id":"c1","object":"chat.completion.chunk","model":"mock-model","choices":[{"index":0,"delta":{"role":"assistant","content":"Salut!"},"finish_reason":null}]}\n\n'
        yield 'data: {"id":"c1","object":"chat.completion.chunk","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
        yield "data: [DONE]\n\n"

    async def fake_followups(**kwargs):
        return []

    async def fake_extract(*args, **kwargs):
        return None

    async def fake_clock():
        return ""

    async def fake_memories(*args, **kwargs):
        return []

    async def fake_cmd(*args, **kwargs):
        return None

    monkeypatch.setattr(chat_mod, "_extract_user_id", lambda req, body: "tester")
    monkeypatch.setattr(chat_mod, "_validate_api_key", lambda req: None)
    monkeypatch.setattr(chat_mod, "load_config", lambda: cfg)
    from services import tool_enable as te

    monkeypatch.setattr(te, "apply_session_overrides", lambda c, s: c)
    monkeypatch.setattr(te, "system_hint", lambda *a, **kw: "")
    monkeypatch.setattr(chat_mod, "_assemble_addon_tools", lambda c, search_enabled=False: [])
    monkeypatch.setattr(chat_mod, "_handle_command", fake_cmd)
    from services import session_chat as sc

    monkeypatch.setattr(
        sc,
        "resolve_route_for_session",
        lambda *a, **kw: {
            "provider": active,
            "auto": False,
            "klass": "simple",
            "reason": "test",
            "model": None,
        },
    )
    monkeypatch.setattr(chat_mod, "tp", chat_mod.tp)
    monkeypatch.setattr(chat_mod.tp, "route_class", lambda *a, **kw: "simple")
    monkeypatch.setattr(chat_mod.tp, "tool_profile_mode", lambda c: "static")
    monkeypatch.setattr(chat_mod.tp, "filter_chat_tools", lambda tools, **kw: (tools, False))
    monkeypatch.setattr(chat_mod.tp, "effective_history_limit", lambda c, p: 10)
    monkeypatch.setattr(chat_mod.providers, "resolve_image_generation_provider", lambda p: None)
    monkeypatch.setattr(chat_mod.providers, "get_secondary_provider", lambda p: None)
    monkeypatch.setattr(chat_mod.providers, "chat_completion_stream", fake_stream)
    monkeypatch.setattr(chat_mod.pc, "resolve_thinking", lambda *a, **kw: None)
    monkeypatch.setattr(chat_mod.pc, "supports_kv_cache", lambda p: False)
    monkeypatch.setattr(chat_mod, "resolve_provider_personality", lambda p, c: ("You are HASSAI.", ""))
    monkeypatch.setattr(chat_mod, "build_stable_system_parts", lambda **kw: ["You are HASSAI."])
    monkeypatch.setattr(chat_mod, "retrieve_relevant_memories", fake_memories)
    monkeypatch.setattr(chat_mod, "get_conversation_history", lambda *a, **kw: [])
    monkeypatch.setattr(chat_mod, "_build_followups_for_turn", fake_followups)
    monkeypatch.setattr(chat_mod, "_safe_extract", fake_extract)
    monkeypatch.setattr(chat_mod, "add_conversation_message", lambda *a, **kw: None)
    monkeypatch.setattr(chat_mod, "add_usage_stat", lambda *a, **kw: None)
    monkeypatch.setattr(chat_mod.ha_api, "clock_context_for_prompt", fake_clock)
    monkeypatch.setattr(chat_mod.ha_api, "ha_system_hint", lambda *a, **kw: "")
    monkeypatch.setattr(chat_mod.ha_api, "get_ha_timezone", lambda: "UTC", raising=False)
    monkeypatch.setattr("core.identity.user_context_for_prompt", lambda *a, **kw: "")

    try:
        yield chat_mod
    finally:
        core_db.close_all_connections()


async def _stream_events(chat_mod, body: dict) -> list[dict]:
    resp = await chat_mod.chat_completions(_make_request(body))
    assert resp.status_code == 200
    raw = ""
    async for chunk in resp.body_iterator:
        raw += chunk if isinstance(chunk, str) else chunk.decode("utf-8")
    events: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            events.append({"_done": True})
            continue
        events.append(json.loads(payload))
    return events


def test_stream_delivers_content_delta_and_skips_empty_choices(route_env):
    chat_mod = route_env
    events = asyncio.run(
        _stream_events(
            chat_mod,
            {
                "model": "mock-model",
                "stream": True,
                "messages": [{"role": "user", "content": "salut"}],
            },
        )
    )

    # Activity events (hassai) and OpenAI chunks share the stream; clients
    # must find the final text as standard choices[0].delta.content chunks.
    content = "".join(
        (ev["choices"][0].get("delta") or {}).get("content") or ""
        for ev in events
        if isinstance(ev.get("choices"), list) and ev["choices"]
    )
    assert content.strip() == "Salut!"

    # No chunk may carry an empty `choices` list.
    for ev in events:
        if "choices" in ev:
            assert isinstance(ev["choices"], list) and len(ev["choices"]) >= 1

    assert any(
        isinstance(ev.get("choices"), list)
        and ev["choices"]
        and ev["choices"][0].get("finish_reason") == "stop"
        for ev in events
    )
    done_idx = next(i for i, ev in enumerate(events) if ev.get("_done"))
    # Nothing OpenAI-shaped may follow [DONE]; only HASSAI activity events do.
    for ev in events[done_idx + 1:]:
        assert "choices" not in ev
