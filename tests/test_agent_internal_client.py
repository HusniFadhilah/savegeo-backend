"""Regression: agent execute=true built a sync httpx.Client on the async-only ASGITransport and crashed."""
from __future__ import annotations

from fastapi import FastAPI, Header

from app.services.agent_service import internal_client


def test_internal_client_reaches_the_app_and_forwards_authorization():
    app = FastAPI()

    @app.get("/who")
    def who(authorization: str | None = Header(None)):
        return {"authorization": authorization}

    client = internal_client(app, {"Authorization": "Bearer abc"})
    try:
        response = client.get("/who")
    finally:
        client.close()
    assert response.status_code == 200 and response.json() == {"authorization": "Bearer abc"}


def test_internal_client_turns_server_errors_into_responses():
    app = FastAPI()

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret detail")

    client = internal_client(app, {})
    try:
        assert client.get("/boom").status_code == 500
    finally:
        client.close()
