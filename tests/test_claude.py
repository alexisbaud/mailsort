"""Client Claude des dossiers (plan J3, 3.5.2) : requête envoyée, lecture de la réponse,
refus, erreurs, coût. Aucun appel réseau : transport HTTP simulé."""

import json

import anthropic
import httpx2
import pytest

from mailsort.claude import (
    FALLBACK_BETA,
    RESPONSE_SCHEMA,
    SYSTEM_PROMPT,
    ClaudeAuthError,
    ClaudeClient,
    ClaudeError,
    ClaudeRefusal,
    cost_usd,
)

PROPOSAL = {"description": None, "sender_notes": [], "reasoning": "Nothing to change."}


def message(content=None, stop_reason="end_turn", **extra):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": content
        if content is not None
        else [{"type": "text", "text": json.dumps(PROPOSAL)}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 12_000, "output_tokens": 800},
        **extra,
    }


def client_for(*responses):
    requests = []
    queue = list(responses)

    def handler(request):
        requests.append(request)
        status, body = queue.pop(0)
        return httpx2.Response(status, json=body, headers={"request-id": "req_1"})

    sdk = anthropic.Anthropic(
        api_key="test",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return ClaudeClient("test", client=sdk), requests


def test_request_and_answer():
    client, requests = client_for((200, message()))
    answer = client.propose(SYSTEM_PROMPT, "<label id='banking'/>")
    (request,) = requests
    body = json.loads(request.content)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == SYSTEM_PROMPT
    assert body["messages"] == [{"role": "user", "content": "<label id='banking'/>"}]
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": RESPONSE_SCHEMA}
    assert body["fallbacks"] == "default"
    assert FALLBACK_BETA in request.headers["anthropic-beta"]
    assert answer.proposal == PROPOSAL
    assert (answer.input_tokens, answer.output_tokens) == (12_000, 800)
    assert answer.cost_usd == pytest.approx((12_000 * 2 + 800 * 10) / 1e6)


def test_thinking_blocks_are_skipped():
    content = [
        {"type": "thinking", "thinking": "", "signature": "s"},
        {"type": "text", "text": json.dumps(PROPOSAL)},
    ]
    client, _ = client_for((200, message(content=content)))
    assert client.propose("s", "d").proposal == PROPOSAL


def test_refusal_is_its_own_error():
    refusal = message(
        content=[],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "general_harms", "explanation": None},
    )
    client, _ = client_for((200, refusal))
    with pytest.raises(ClaudeRefusal, match="general_harms"):
        client.propose("s", "d")


@pytest.mark.parametrize(
    ("status", "error"), [(401, ClaudeAuthError), (529, ClaudeError), (400, ClaudeError)]
)
def test_http_errors(status, error):
    body = {"type": "error", "error": {"type": "x", "message": "simulée"}}
    client, _ = client_for((status, body))
    with pytest.raises(error):
        client.propose("s", "d")


def test_cut_answer_is_an_error():
    client, _ = client_for((200, message(stop_reason="max_tokens")))
    with pytest.raises(ClaudeError, match="coupée"):
        client.propose("s", "d")


def test_missing_key():
    with pytest.raises(ClaudeAuthError):
        ClaudeClient("")


def test_cost_of_an_unknown_model_uses_sonnet_prices():
    assert cost_usd("claude-x", 1_000_000, 0) == 2.0
