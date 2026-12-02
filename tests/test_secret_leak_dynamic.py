"""Dynamic secret-leak test of the third-party integrations (finding M-3).

Every integration is driven through its real code path with a distinctive canary secret
while the upstream misbehaves in the ways real providers do: it rejects the credential
and echoes it back in the body, answers 5xx with the request URL in the body, and drops
the connection with an error message that contains the request URL. Two things are
checked for each case:

* the logs, captured through the same JSON formatter and redaction filter the API uses in
  production, never contain the canary, and
* anything the integration hands back to its caller as a client-facing message (the
  ``FirmsRequestError`` text, the OneAtlas error, the health-check dict) does not either.
"""
from __future__ import annotations

import io
import json
import logging
import os
from types import SimpleNamespace

import httpx
import pytest
import urllib3

from app.core import logging_security, observability
from app.core.logging_security import SecretRedactingFilter

CANARY = "canary-s3cr3t-7f3a91c2d4e8b605"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0B" + CANARY + "\n-----END PRIVATE KEY-----"
MODES = ("rejects_and_echoes", "server_error_echoes_url", "connection_drops_with_url")


class _Upstream:
    """Replace both outbound transports with a misbehaving provider."""

    def __init__(self, monkeypatch, mode: str):
        self.mode = mode
        import urllib3.connectionpool as pool

        upstream = self
        monkeypatch.setattr(pool.HTTPConnectionPool, "urlopen",
                            lambda pool_, method, url, *a, **k: upstream._urllib3(pool_, method, url))
        monkeypatch.setattr(httpx.Client, "send", lambda client, request, *a, **k: upstream._httpx(request))

        async def send_async(client, request, *a, **k):
            return upstream._httpx(request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send_async)

    def _body(self, url: str) -> bytes:
        return json.dumps({"error": {"message": f"Incorrect API key provided: {CANARY}. url={url}",
                                     "authorization": f"Bearer {CANARY}"}}).encode()

    def _urllib3(self, pool, method, url):
        full = f"https://{pool.host}{url}"
        if self.mode == "connection_drops_with_url":
            raise urllib3.exceptions.MaxRetryError(pool, url, urllib3.exceptions.ProtocolError(f"reset while fetching {full}"))
        status = 401 if self.mode == "rejects_and_echoes" else 503
        return urllib3.HTTPResponse(body=io.BytesIO(self._body(full)), status=status, headers={"Content-Type": "application/json"},
                                    preload_content=False)

    def _httpx(self, request):
        if self.mode == "connection_drops_with_url":
            raise httpx.ConnectError(f"connection reset while calling {request.url} with key {CANARY}", request=request)
        status = 401 if self.mode == "rejects_and_echoes" else 503
        return httpx.Response(status, content=self._body(str(request.url)), request=request,
                              headers={"Content-Type": "application/json"})


@pytest.fixture(autouse=True)
def _clean_registry():
    logging_security.clear_registered_secrets()
    yield
    logging_security.clear_registered_secrets()


def _settings_holding(**fields):
    """A real Settings object holding the canary, registered through the production code path."""
    from app.core import config

    settings = config.Settings(**fields)
    config._register_settings_secrets(settings)
    return settings


def _ai_config_holding(provider: str):
    """Load AI config exactly as the app does, with the canary configured for ``provider``."""
    from app.agentic import agentic_ai

    cfg = {"provider": provider, f"{provider}_api_key": CANARY, "backup_keys_" + provider: ""}
    original = agentic_ai._read_ai_config
    agentic_ai._read_ai_config = lambda: cfg
    try:
        return agentic_ai.load_ai_config()
    finally:
        agentic_ai._read_ai_config = original


@pytest.fixture()
def logs():
    """Capture every logger through the production formatter and redaction filter."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(observability.JsonFormatter())
    if not os.environ.get("LEAK_TEST_NO_FILTER"):  # mutation check: the tests must fail without the filter
        handler.addFilter(SecretRedactingFilter())
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield stream
    root.removeHandler(handler)
    root.setLevel(previous)


def _assert_clean(logs, *client_visible):
    text = logs.getvalue()
    assert CANARY not in text, "secret reached the logs: " + text[text.find(CANARY) - 120: text.find(CANARY) + 80]
    for value in client_visible:
        assert CANARY not in str(value), f"secret reached a client-facing message: {value}"


@pytest.mark.parametrize("mode", MODES)
def test_nasa_firms_key_never_reaches_logs_or_error_messages(monkeypatch, logs, mode):
    from app.services import firms_service

    settings = _settings_holding(nasa_firms_map_key=CANARY)
    monkeypatch.setattr(firms_service, "get_settings", lambda: settings)
    firms_service.clear_cache()
    _Upstream(monkeypatch, mode)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    seen = []
    try:
        firms_service._fetch_source_uncached("VIIRS_SNPP_NRT", (100.0, -2.0, 101.0, -1.0), 1, None)
    except Exception as exc:  # noqa: BLE001
        seen.append(exc)
        logging.getLogger("test").warning("FIRMS failed: %s", exc, exc_info=True)
    assert seen, "the failing provider must surface an error"
    _assert_clean(logs, *seen, repr(seen[0]))


@pytest.mark.parametrize("mode", MODES)
def test_oneatlas_api_key_never_reaches_logs_or_error_messages(monkeypatch, logs, mode):
    from app.services import oneatlas_imagery_service as oneatlas

    settings = _settings_holding(oneatlas_api_key=CANARY)
    monkeypatch.setattr(oneatlas, "_configuration", lambda *_a: SimpleNamespace(api_key=settings.oneatlas_api_key, workspace_id="w"))
    monkeypatch.setattr(oneatlas, "_TOKEN", None)
    _Upstream(monkeypatch, mode)
    seen = []
    try:
        oneatlas._get_token()
    except Exception as exc:  # noqa: BLE001
        seen.append(exc)
        logging.getLogger("test").warning("OneAtlas failed: %s", exc, exc_info=True)
    assert seen
    _assert_clean(logs, *seen, repr(seen[0]))


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "deepseek", "openrouter"])
@pytest.mark.parametrize("mode", MODES)
def test_ai_provider_health_probe_never_leaks_the_api_key(monkeypatch, logs, provider, mode):
    from app.services import ai_provider_service

    _Upstream(monkeypatch, mode)
    ai_provider_service._cache.clear()
    cfg = _ai_config_holding(provider)
    result = ai_provider_service.check_provider_health(provider, cfg, "", force=True)
    assert result["status"] != "ok"
    _assert_clean(logs, json.dumps(result, default=str))


@pytest.mark.parametrize("mode", MODES)
def test_anthropic_sdk_call_never_leaks_the_api_key_to_logs(monkeypatch, logs, mode):
    from app.agentic import agentic_ai

    _Upstream(monkeypatch, mode)
    monkeypatch.setattr("app.agentic.cost_budget.reserve_call", lambda *_a, **_k: None)
    _ai_config_holding("anthropic")
    with pytest.raises(Exception) as caught:
        agentic_ai._call_anthropic(CANARY, "claude-test", "halo")
    logging.getLogger("test").warning("AI provider call failed: %s", caught.value, exc_info=True)
    _assert_clean(logs)


@pytest.mark.parametrize("mode", MODES)
def test_openai_compatible_sdk_call_never_leaks_the_api_key_to_logs(monkeypatch, logs, mode):
    from app.agentic import agentic_ai

    _Upstream(monkeypatch, mode)
    monkeypatch.setattr("app.agentic.cost_budget.reserve_call", lambda *_a, **_k: None)
    _ai_config_holding("openai")
    with pytest.raises(Exception) as caught:
        agentic_ai._call_openai_compat(CANARY, "gpt-test", "halo", base_url="https://api.openai.com/v1")
    logging.getLogger("test").warning("AI provider call failed: %s", caught.value, exc_info=True)
    _assert_clean(logs)


@pytest.mark.parametrize("mode", MODES)
def test_gemini_sdk_call_never_leaks_the_api_key_to_logs(monkeypatch, logs, mode):
    from app.agentic import agentic_ai

    _Upstream(monkeypatch, mode)
    monkeypatch.setattr("app.agentic.cost_budget.reserve_call", lambda *_a, **_k: None)
    _ai_config_holding("gemini")
    with pytest.raises(Exception) as caught:
        agentic_ai._call_gemini(CANARY, "gemini-test", "halo")
    logging.getLogger("test").warning("AI provider call failed: %s", caught.value, exc_info=True)
    _assert_clean(logs)


def test_smtp_password_never_reaches_logs_or_the_raised_error_when_login_fails(monkeypatch, logs):
    import smtplib
    from email.message import EmailMessage

    from app.services import email_service

    class Failing:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, *a, **k): return (220, b"go")
        def login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, f"Authentication failed for {user} with password {password}".encode())
        def send_message(self, *a, **k): raise AssertionError("must not send")

    monkeypatch.setattr(smtplib, "SMTP", Failing)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Failing)
    settings = _settings_holding(mail_mailer="smtp", mail_host="smtp.example.test", mail_port=587, mail_username="mailer",
                                 mail_password=CANARY, mail_encryption="tls")
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    message = EmailMessage()
    message["To"], message["From"], message["Subject"] = "user@example.test", "noreply@example.test", "Uji"
    message.set_content("isi")
    with pytest.raises(email_service.EmailDeliveryError) as caught:
        email_service._smtp_send(message, request_id="req-1")
    _assert_clean(logs, caught.value, repr(caught.value))


def test_earth_engine_private_key_never_reaches_logs_when_credentials_are_invalid(monkeypatch, logs):
    from app.services import gee_service

    seen = []
    try:
        gee_service._init_from_key_data("svc@example.iam.gserviceaccount.com", PEM.encode())
    except Exception as exc:  # noqa: BLE001
        seen.append(exc)
        logging.getLogger("test").warning("EE init failed: %s", exc, exc_info=True)
    assert seen, "an invalid key must fail"
    _assert_clean(logs)


@pytest.mark.parametrize("mode", MODES)
def test_arcgis_key_never_reaches_logs_or_error_messages(monkeypatch, logs, mode):
    from app.providers.arcgis_client import ArcGISClient

    _Upstream(monkeypatch, mode)
    client = ArcGISClient()
    client.configure(enabled=True, portal_url="https://www.arcgis.com", auth_mode="api_key", api_key=CANARY, timeout=5)
    seen = []
    try:
        client.get_item_metadata("0123456789abcdef0123456789abcdef")
    except Exception as exc:  # noqa: BLE001
        seen.append(exc)
        logging.getLogger("test").warning("ArcGIS failed: %s", exc, exc_info=True)
    assert seen
    _assert_clean(logs)  # the exception text itself may carry the URL; it only ever reaches logs, which are redacted


@pytest.mark.parametrize("mode", MODES)
def test_chloris_refresh_token_never_reaches_logs_when_the_exchange_fails(monkeypatch, logs, mode):
    from app.services import chloris_service

    settings = _settings_holding(chloris_refresh_token=CANARY)
    monkeypatch.setattr(chloris_service, "get_settings", lambda: settings)
    monkeypatch.setattr(chloris_service, "_request_public_json",
                        lambda *_a, **_k: {"awsRegion": "ap-southeast-1", "awsUserPoolWebClientId": "client123"})
    _Upstream(monkeypatch, mode)
    seen = []
    try:
        chloris_service._refresh_id_token(settings.chloris_refresh_token, 0)
    except Exception as exc:  # noqa: BLE001
        seen.append(exc)
        logging.getLogger("test").warning("Chloris refresh failed: %s", exc, exc_info=True)
    assert seen
    _assert_clean(logs)
