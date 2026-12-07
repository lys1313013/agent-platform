"""Model options persist through the admin API and reach the provider request body."""

import json
from uuid import uuid4

import httpx
import openai
import pytest

from agent_platform.auth.dependencies import require_admin
from agent_platform.db.models import LLMProvider, User
from agent_platform.interface.api import app
from agent_platform.llm import LLMMessage, OpenAIProvider


@pytest.mark.parametrize("service_tier", [None, "fast", "priority"])
async def test_chat_completions_sends_model_options_for_both_modes(service_tier):
    requests = []

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        requests.append(body)
        result = {"id": "test", "created": 1, "model": "gpt-6.2-sol"}
        if body["stream"]:
            result["object"] = "chat.completion.chunk"
            result["choices"] = [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(result)}\n\ndata: [DONE]\n\n",
            )
        result["object"] = "chat.completion"
        result["choices"] = [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]
        return httpx.Response(200, json=result)

    base_url = "https://example.test/v1"
    extras = {"reasoning_effort": "low"} if service_tier else None
    provider = OpenAIProvider(
        model="gpt-6.2-sol", base_url=base_url, api_key="test", service_tier=service_tier,
        extra_request_params=extras,
    )
    await provider.client.close()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        provider.client = openai.AsyncOpenAI(base_url=base_url, api_key="test", http_client=http)
        messages = [LLMMessage(role="user", content="hello")]
        assert (await provider.complete(messages)).content == "ok"
        assert any(chunk.content == "ok" for chunk in [chunk async for chunk in provider.stream(messages)])

    assert [body["stream"] for body in requests] == [False, True]
    for body in requests:
        assert body["messages"] == [{"role": "user", "content": "hello"}]
        if service_tier is None:
            assert "service_tier" not in body and "reasoning_effort" not in body
        else:
            assert body["service_tier"] == service_tier
            assert body["reasoning_effort"] == "low"


@pytest.mark.postgres
async def test_admin_persists_validates_and_clears_model_options(client, db_session):
    tenant_id = uuid4()
    app.dependency_overrides[require_admin] = lambda: User(tenant_id=tenant_id)
    responses = LLMProvider(tenant_id=tenant_id, name="Responses", provider_type="openai_responses")
    chat = LLMProvider(tenant_id=tenant_id, name="Chat", provider_type="openai")
    db_session.add_all([responses, chat])
    await db_session.commit()

    prefix = "/api/admin/models"
    model = {"name": "Sol", "model_name": "gpt-6.2-sol", "provider_id": str(responses.id)}
    options = {"service_tier": "ultrafast", "extra_request_params": {"reasoning": {"effort": "low"}}}
    created = await client.post(prefix, json={**model, **options})
    assert created.status_code == 200, created.text
    model_url = f"{prefix}/{created.json()['id']}"
    await db_session.commit()
    db_session.expunge_all()

    listed = (await client.get(prefix)).json()[0]
    assert {key: listed[key] for key in options} == options

    blocked = await client.put(model_url, json={"provider_id": str(chat.id)})
    assert blocked.status_code == 422 and "Responses API" in blocked.json()["detail"]
    blocked = await client.put(f"{prefix}/providers/{responses.id}", json={"provider_type": "openai"})
    assert blocked.status_code == 422 and "Responses API" in blocked.json()["detail"]
    blocked = await client.put(model_url, json={"extra_request_params": {"stream": False, "store": True}})
    assert blocked.status_code == 422 and "store, stream" in blocked.json()["detail"]
    assert (await client.put(model_url, json={"extra_request_params": []})).status_code == 422
    invalid_jsonb = {"extra_request_params": {"metadata": {"key": "\x00"}}}
    assert (await client.put(model_url, json=invalid_jsonb)).status_code == 422

    renamed = await client.put(model_url, json={"name": "Sol Ultrafast"})
    assert {key: renamed.json()[key] for key in options} == options
    cleared = await client.put(model_url, json={
        "provider_id": str(chat.id), "service_tier": None, "extra_request_params": None,
    })
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["provider_name"] == chat.name
    assert all(cleared.json()[key] is None for key in options)
    assert (await client.put(f"{prefix}/providers/{responses.id}", json={"provider_type": "openai"})).status_code == 200
