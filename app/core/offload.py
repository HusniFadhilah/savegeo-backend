"""Encode large route results off the event loop (finding T-3).

FastAPI encodes the value an ``async def`` route returns (``jsonable_encoder`` + ``json.dumps``) on the
event loop thread. For heavy routes whose work already runs in the threadpool, that last step can still
take seconds for a large GeoJSON or analysis result: a 300-polygon shapefile converts to 12.6 MB of JSON,
and encoding it blocked every other request of the worker (light endpoints rose from 341 ms to 5.4 s p95
on staging, 5 December 2026). ``offload_json`` moves that step to the threadpool. The bytes are identical
to FastAPI's JSONResponse; a route that already returns a Response is passed through unchanged.
"""
from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable
from typing import Any, ParamSpec

from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

P = ParamSpec("P")


def encode_json(content: Any) -> bytes:
    """Same rendering as starlette.responses.JSONResponse after FastAPI's jsonable_encoder."""
    return json.dumps(jsonable_encoder(content), ensure_ascii=False, allow_nan=False, indent=None,
                      separators=(",", ":")).encode("utf-8")


def offload_json(route: Callable[P, Awaitable[Any]]) -> Callable[P, Awaitable[Any]]:
    @functools.wraps(route)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
        result = await route(*args, **kwargs)
        if isinstance(result, Response):
            return result
        return Response(content=await run_in_threadpool(encode_json, result), media_type="application/json")

    return wrapper
