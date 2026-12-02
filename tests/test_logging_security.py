import io
import logging

from app.core.logging_security import SecretRedactingFilter


def test_log_messages_redact_auth_headers_tokens_and_signed_urls():
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.addFilter(SecretRedactingFilter())
    logger = logging.getLogger("test.security.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    logger.error("provider failed Authorization: Bearer abc.def.ghi api_key=%s", "secret-value")
    logger.error("upstream %s", "https://example.test/data?token=private&ok=1")

    rendered = output.getvalue()
    assert "abc.def.ghi" not in rendered
    assert "secret-value" not in rendered
    assert "token=private" not in rendered
    assert "[REDACTED]" in rendered


def test_exception_traceback_is_redacted_before_emission():
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.addFilter(SecretRedactingFilter())
    logger = logging.getLogger("test.security.traceback")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.ERROR)

    try:
        raise RuntimeError("database password=very-secret-value")
    except RuntimeError:
        logger.exception("request failed request_id=%s", "req-123")

    rendered = output.getvalue()
    assert "req-123" in rendered
    assert "very-secret-value" not in rendered
    assert "password=[REDACTED]" in rendered



def test_registered_secret_values_are_removed_even_inside_prose():
    from app.core import logging_security as ls

    ls.clear_registered_secrets()
    try:
        prose_secret = "-".join(("prose", "secret", "0123456789"))  # built at runtime: not a real credential
        ls.register_secret(prose_secret)
        ls.register_secret("short")  # below the minimum length: never registered
        ls.register_secret("a b/c+d=e&secret value")
        text = f"Incorrect API key provided: {prose_secret} (also a%20b%2Fc%2Bd%3De%26secret%20value) short"
        cleaned = ls.redact_log_text(text)
        assert prose_secret not in cleaned and "a%20b%2Fc%2Bd" not in cleaned
        assert "short" in cleaned and ls.registered_secret_count() >= 2
    finally:
        ls.clear_registered_secrets()


def test_only_credential_like_setting_names_are_registered():
    from app.core import logging_security as ls

    assert all(ls.looks_secret(name) for name in ("openai_api_key", "mail_password", "chloris_refresh_token", "nasa_firms_map_key", "jwt_secret_key"))
    assert not any(ls.looks_secret(name) for name in ("auth_cookie_name", "token_url", "access_token_expire_minutes", "app_name", "database_url"))


def test_signed_url_signatures_are_redacted():
    from app.core.logging_security import redact_log_text

    url = "https://account.blob.core.windows.net/c/a.tif?sv=2024&se=2026-12-02T10%3A00Z&sr=b&sig=AbCdEf%2Bsignature123%3D&x-goog-signature=deadbeef01"
    cleaned = redact_log_text(f"GET {url} failed")
    assert "AbCdEf" not in cleaned and "deadbeef01" not in cleaned and "sv=2024" in cleaned
