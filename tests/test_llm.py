import json
import urllib.parse

import httpx
import pytest
import responses

from mstr2pbi.config import LlmSettings, Settings
from mstr2pbi.llm.auth import TokenProvider, get_bearer_token
from mstr2pbi.llm.client import PreflightError, get_llm, preflight

PLAT = "https://platform.test"
DISC = f"{PLAT}/identity/accounts/digitalai/.well-known/openid-configuration/"
TOK = "https://idp.test/token"


def llm_settings(**kw):
    base = dict(
        platform_url=PLAT, llm_service_url="https://llm.test/v1", account_id="acc-1",
        app_name="mstr2pbi", platform_login_id="cid", platform_login_secret="s3cret",
    )
    base.update(kw)
    return LlmSettings(**base)


def mock_idp(expires_in=300, token="tok-1"):
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    body = {"access_token": token}
    if expires_in is not None:
        body["expires_in"] = expires_in
    responses.add(responses.POST, TOK, json=body)


@responses.activate
def test_token_flow_posts_client_credentials():
    mock_idp(expires_in=120)
    tok, exp = get_bearer_token("digitalai", "cid", "s3cret", PLAT, ("openid", "dai-svc"), 10, now=lambda: 1000.0)
    assert tok == "tok-1" and exp == 1120.0
    assert responses.calls[0].request.url == DISC
    form = urllib.parse.parse_qs(responses.calls[1].request.body)
    assert form["grant_type"] == ["client_credentials"]
    assert form["scope"] == ["openid dai-svc"]


@responses.activate
def test_expires_in_defaults_to_300():
    mock_idp(expires_in=None)
    _, exp = get_bearer_token("digitalai", "cid", "x", PLAT, ("openid",), 10, now=lambda: 0.0)
    assert exp == 300.0


@responses.activate
def test_auth_error_does_not_leak_secret():
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, status=401)
    from mstr2pbi.llm.auth import AuthTokenError
    with pytest.raises(AuthTokenError) as ei:
        get_bearer_token("digitalai", "cid", "s3cret", PLAT, ("openid",), 10)
    assert "s3cret" not in str(ei.value) and "401" in str(ei.value)


@responses.activate
def test_token_provider_refreshes_near_expiry():
    mock_idp(expires_in=300)
    clock = [0.0]
    tp = TokenProvider(llm_settings(), clock=lambda: clock[0])
    assert tp.token() == "tok-1"
    clock[0] = 100
    tp.token()
    assert len([c for c in responses.calls if c.request.method == "POST"]) == 1
    clock[0] = 250  # within 60s of expiry (300)
    tp.token()
    assert len([c for c in responses.calls if c.request.method == "POST"]) == 2


@responses.activate
def test_get_llm_sets_headers_and_model():
    mock_idp()
    s = Settings.model_construct(llm=llm_settings())
    llm = get_llm(s)
    assert llm.model_name == "anthropic.claude-sonnet-4-6"
    assert llm.temperature == 0
    assert llm.max_tokens == 8096
    assert llm.default_headers == {"X-Digitalai-Account-ID": "acc-1", "X-Digitalai-AppName": "mstr2pbi"}


def _chat_ok(tool=False):
    msg = {"role": "assistant", "content": "ok"}
    if tool:
        msg["content"] = None
        msg["tool_calls"] = [{"id": "c1", "type": "function",
                              "function": {"name": "ping", "arguments": json.dumps({"value": "pong"})}}]
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": msg}]}


@responses.activate
def test_retry_on_429_then_success():
    mock_idp()
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": "slow"})
        return httpx.Response(200, json=_chat_ok())

    llm = get_llm(Settings.model_construct(llm=llm_settings()),
                  http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert llm.invoke("hi").content == "ok"
    assert len(seen) == 2 and seen[0] == "Bearer tok-1"


@responses.activate
def test_preflight_ok_when_tool_called():
    mock_idp()
    llm = get_llm(Settings.model_construct(llm=llm_settings()),
                  http_client=httpx.Client(transport=httpx.MockTransport(
                      lambda r: httpx.Response(200, json=_chat_ok(tool=True)))))
    preflight(llm)


@responses.activate
def test_preflight_fails_clearly_when_model_does_not_call_tool():
    mock_idp()
    llm = get_llm(Settings.model_construct(llm=llm_settings()),
                  http_client=httpx.Client(transport=httpx.MockTransport(
                      lambda r: httpx.Response(200, json=_chat_ok(tool=False)))))
    with pytest.raises(PreflightError, match="tool"):
        preflight(llm)


# --- identity-server transient failure handling ---
from mstr2pbi.llm.auth import AuthTokenError  # noqa: E402


def _post_calls():
    return [c for c in responses.calls if c.request.method == "POST"]


def _get(**kw):
    sleeps = []
    out = get_bearer_token("digitalai", "cid", "s3cret", PLAT, ("openid",), 10,
                           sleep=sleeps.append, **kw)
    return out, sleeps


@responses.activate
def test_discovery_503_then_200_succeeds():
    responses.add(responses.GET, DISC, status=503)
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, json={"access_token": "t"})
    (tok, _), sleeps = _get(max_retries=3)
    assert tok == "t" and len(sleeps) == 1


@responses.activate
def test_token_post_429_then_200_succeeds():
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, status=429)
    responses.add(responses.POST, TOK, json={"access_token": "t"})
    (tok, _), _s = _get(max_retries=3)
    assert tok == "t" and len(_post_calls()) == 2


@responses.activate
def test_token_post_401_fails_after_one_attempt():
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, status=401)
    sleeps = []
    with pytest.raises(AuthTokenError):
        get_bearer_token("digitalai", "cid", "s3cret", PLAT, ("openid",), 10,
                         max_retries=3, sleep=sleeps.append)
    assert len(_post_calls()) == 1 and sleeps == []


@responses.activate
def test_persistent_5xx_exhausts_retries_without_leaking():
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, status=502)
    sleeps = []
    with pytest.raises(AuthTokenError) as ei:
        get_bearer_token("digitalai", "cid", "s3cret", PLAT, ("openid",), 10,
                         max_retries=2, sleep=sleeps.append)
    assert len(_post_calls()) == 3 and len(sleeps) == 2
    msg = str(ei.value)
    assert "s3cret" not in msg and "idp.test" not in msg and "502" in msg


@responses.activate
def test_token_provider_honours_max_retries():
    responses.add(responses.GET, DISC, json={"token_endpoint": TOK})
    responses.add(responses.POST, TOK, status=500)
    responses.add(responses.POST, TOK, json={"access_token": "t"})
    tp = TokenProvider(llm_settings(max_retries=1), sleep=lambda _s: None)
    assert tp.token() == "t"
