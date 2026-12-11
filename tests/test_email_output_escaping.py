"""OBS-16: names are stored as typed and escaped where they are rendered.

The password-reset email is the only server-rendered HTML that carries an
account-supplied value, so it must escape it.
"""
from app.services import email_service


def test_password_reset_email_escapes_account_supplied_html(monkeypatch):
    sent = []
    monkeypatch.setattr(email_service, "_sender", lambda _mail: "SaveGeo <noreply@example.test>")
    monkeypatch.setattr(email_service, "_effective_mail_config", lambda _db=None: None)
    monkeypatch.setattr(email_service, "_smtp_send", lambda message, **_kwargs: sent.append(message))

    email_service.send_password_reset_email(
        "someone@example.test",
        '<img src=x onerror="alert(1)">',
        'https://savegeo.example.test/reset?token=a"b<c',
    )

    html_part = next(part for part in sent[0].walk() if part.get_content_type() == "text/html")
    body = html_part.get_content()
    assert "<img" not in body
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in body
    assert 'token=a&quot;b&lt;c' in body
