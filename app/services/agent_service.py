"""Agentic AI service - capabilities document, plan+analyze, and AI-controller chat.

Ported (business logic unchanged) from legacy `backend/app.py`:
  - _agent_capabilities_document: lines ~1739-1758
  - agent_analyze route body: lines ~1767-1809
  - agent_control route body: lines ~1812-1950

The legacy `agent_analyze` executed whitelisted tool calls via
`app.test_client()` (Flask's in-process test client). The FastAPI equivalent
is an `httpx.Client` bound to the app via `httpx.ASGITransport` - see
`run_agent_analyze` below. `app.main` is imported lazily inside the function
body (not at module level) to avoid a circular import, since `app.main`
imports the routers which import this service module.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.core import observability
from app.core.client_ip import get_client_ip
from app.agentic import agentic_ai, rate_limiter
from app.agentic.geoai_tools import filter_direct_reference_layers
from app.agentic.agentic_ai import (
    build_agent_capabilities,
    execute_agent_plan,
    geoai_with_ai,
    plan_agent_request,
    plan_with_ai,
)
from app.db.models.chat_message import ChatMessage
from app.db.models.chat_session import ChatSession
from app.providers.arcgis_client import get_arcgis_client
from app.registries.landcover_dataset_registry import get_dataset_list
from app.services import ai_provider_service as providers
from app.services.model_catalog_service import list_carbon_models
from app.services.carbon_service import get_carbon_dataset_list

logger = logging.getLogger(__name__)


def build_capabilities_document(
    db: Session,
    request: Request,
    allowed_features: set[str] | None = None,
) -> dict:
    """Build capabilities consumed by the agent planner and frontend."""
    carbon_datasets = get_carbon_dataset_list(db, require_model=True)
    landcover_datasets = get_dataset_list(module="landcover")
    models = list_carbon_models(db)
    features = allowed_features or set()
    if allowed_features is not None:
        if "app.feature.carbon_stock" not in features:
            carbon_datasets = []
            models = []
        if not ({"app.feature.land_cover", "app.feature.land_cover_change"} & features):
            landcover_datasets = []
    arcgis_client = get_arcgis_client()
    capabilities = build_agent_capabilities(
        carbon_datasets=carbon_datasets,
        landcover_datasets=landcover_datasets,
        models=models,
        ee_initialized=bool(getattr(request.app.state, "ee_initialized", False)),
        arcgis_enabled=bool(arcgis_client.is_enabled()),
    )
    if allowed_features is not None:
        tool_features = {
            "analyze_carbon": "app.feature.carbon_stock",
            "analyze_vegetation": "app.feature.vegetation_indices",
            "analyze_vegetation_compare": "app.feature.vegetation_indices",
            "analyze_landcover": "app.feature.land_cover",
            "analyze_landcover_transition": "app.feature.land_cover_change",
        }
        capabilities["tools"] = {
            name: tool for name, tool in capabilities["tools"].items()
            if name not in tool_features or tool_features[name] in allowed_features
        }
    from app.agentic.action_catalog import application_action_catalog
    capabilities["application_actions"] = application_action_catalog(allowed_features)
    return capabilities



def internal_client(app: Any, headers: dict[str, str]):
    """Synchronous in-process HTTP client bound to the app.

    ``httpx.ASGITransport`` is async-only and cannot back a synchronous
    ``httpx.Client``; Starlette's ``TestClient`` is the supported sync bridge.
    The app lifespan is deliberately not started (no ``with`` block): the server
    already runs it.
    """
    from starlette.testclient import TestClient

    return TestClient(app, base_url="http://internal", headers=headers, raise_server_exceptions=False)


def run_agent_analyze(
    db: Session,
    request: Request,
    payload: dict,
    allowed_features: set[str] | None = None,
    owner_key: str = "",
) -> dict:
    """
    Agentic AI entrypoint.

    Body:
      {
        "message": "Analisis karbon AOI ini pakai GEDI",
        "aoi": {...},
        "execute": false
      }

    By default the agent returns a validated plan. Set execute=true to run the
    whitelisted GeoMoka analysis endpoint selected by the planner.
    """
    limits = rate_limiter.get_limits()
    message = str(payload.get("message") or payload.get("prompt") or "")
    if len(message) > limits["max_chars"]:
        from fastapi import HTTPException

        raise HTTPException(status_code=413, detail="Pesan melampaui batas panjang yang diizinkan.")
    allowed, _message, retry_after = rate_limiter.check(owner_key or _client_ip(request))
    if not allowed:
        from fastapi import HTTPException

        raise HTTPException(status_code=429, detail="Batas permintaan AI tercapai. Coba lagi nanti.",
                            headers={"Retry-After": str(retry_after)})

    capabilities = build_capabilities_document(db, request, allowed_features)
    plan = plan_agent_request(payload, capabilities)
    tool_features = {
        "analyze_carbon": "app.feature.carbon_stock",
        "analyze_vegetation": "app.feature.vegetation_indices",
        "analyze_vegetation_compare": "app.feature.vegetation_indices",
        "analyze_landcover": "app.feature.land_cover",
        "analyze_landcover_transition": "app.feature.land_cover_change",
    }
    required = {tool_features[call.get("tool")] for call in plan.get("tool_calls", []) if call.get("tool") in tool_features}
    if allowed_features is not None and not required.issubset(allowed_features):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="Akses ke fitur ini tidak diizinkan. Hubungi administrator jika memerlukan akses.")
    response: dict[str, Any] = {
        "agent": capabilities["agent"],
        "plan": plan,
        "capability_snapshot": {
            "carbon_dataset_count": len(capabilities["datasets"]["carbon"]),
            "landcover_dataset_count": len(capabilities["datasets"]["landcover"]),
            "carbon_model_count": len(capabilities["models"]["carbon"]),
            "earth_engine_initialized": capabilities["runtime"]["earth_engine_initialized"],
            "arcgis_enabled": capabilities["runtime"]["arcgis_enabled"],
        },
    }

    execute = bool(payload.get("execute", False))
    if execute:
        from app.main import app as fastapi_app

        token = request.headers.get("authorization")
        if not token:
            for cookie_name in ("savegeo_user_session", "savegeo_admin_session"):
                cookie_value = request.cookies.get(cookie_name)
                if cookie_value:
                    token = f"Bearer {cookie_value}"
                    break
        headers = {"Authorization": token} if token else {}
        client = internal_client(fastapi_app, headers)
        try:
            response["execution"] = execute_agent_plan(plan, client)
        finally:
            client.close()
    else:
        response["execution"] = {
            "executed": False,
            "reason": "Set execute=true untuk menjalankan workflow yang sudah direncanakan.",
        }

    return response


def _client_ip(request: Request) -> str:
    return get_client_ip(request)


class _AiCallError(Exception):
    def __init__(self, selection: tuple[str, str], cause: BaseException):
        super().__init__(str(cause))
        self.provider, self.model = selection
        self.cause = cause


_DOWN_STATUSES = {"unreachable", "timeout", "unconfigured", "invalid_url", "model_missing", "auth_failed"}


def _redact_secrets(text: str, cfg: dict) -> str:
    """Strip configured API keys from text before it is logged."""
    for key, value in cfg.items():
        if "api_key" in key or key.startswith("backup_keys_"):
            for secret in str(value or "").splitlines():
                if len(secret.strip()) >= 8:
                    text = text.replace(secret.strip(), "***")
    return text


def _is_connectivity_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, (ConnectionError, TimeoutError)) or "connection" in text or "timed out" in text


def _run_with_fallback(compute, cfg: dict, primary: tuple[str, str]) -> tuple[dict, dict]:
    """Run ``compute`` with ``primary``; on an outage use the admin fallback if it is healthy."""
    from app.agentic.cost_budget import AICostBudgetError

    fallback = providers.fallback_selection(cfg, primary)
    cached = providers.peek_cached_health(primary[0], cfg, primary[1])
    primary_error: BaseException | None = None

    if cached is not None and cached["status"] in _DOWN_STATUSES:
        primary_error = ConnectionError(f"provider {primary[0]} marked {cached['status']}")
    else:
        try:
            with agentic_ai.ai_selection(*primary), observability.track_integration(f"ai_{primary[0]}"):
                return compute(), {"provider": primary[0], "model": primary[1], "fallback_used": False}
        except Exception as exc:  # noqa: BLE001 - classified below
            budget_fallback = isinstance(exc, AICostBudgetError) and exc.status_code == 429
            if not (fallback and (providers.is_availability_error(exc) or budget_fallback)):
                raise _AiCallError(primary, exc) from exc
            if not budget_fallback and _is_connectivity_error(exc):
                providers.mark_unavailable(primary[0], cfg, primary[1], "unreachable")
            primary_error = exc

    if fallback and providers.check_provider_health(fallback[0], cfg, fallback[1])["status"] == "ok":
        reason = "primary_model_over_budget" if isinstance(primary_error, AICostBudgetError) else "provider_unavailable"
        observability.record_fallback("ai_provider", reason)
        try:
            with agentic_ai.ai_selection(*fallback), observability.track_integration(f"ai_{fallback[0]}"):
                result = compute()
        except Exception as exc:  # noqa: BLE001
            raise _AiCallError(fallback, exc) from exc
        return result, {
            "provider": fallback[0], "model": fallback[1], "fallback_used": True,
            "fallback_from": primary[0],
            "fallback_reason": "primary_model_over_budget" if isinstance(primary_error, AICostBudgetError) else "provider_unavailable",
        }
    raise _AiCallError(primary, primary_error)


def _user_error_message(provider: str, exc: BaseException) -> tuple[str, bool, int]:
    """Return ``(fixed Indonesian message, retryable, HTTP status)``; never includes raw error text.

    A provider that is down, busy, out of quota or not configured is a 503
    (OBS-22): the service is unavailable, the server did not crash. Anything
    unclassified stays a 500.
    """
    err_str = str(exc)
    if provider == "ollama" and providers.is_availability_error(exc):
        return (
            "Ollama tidak tersedia saat ini. Pastikan server Ollama berjalan atau pilih provider lain "
            "(percakapan Anda tetap tersimpan).",
            True,
            503,
        )
    if any(code in err_str for code in ("503", "UNAVAILABLE", "overloaded", "529")):
        return "Server AI sedang sibuk. Coba lagi dalam beberapa detik.", True, 503
    if "429" in err_str or "quota" in err_str.lower():
        return "Batas kuota AI tercapai. Coba lagi nanti atau ganti model/provider di admin.", True, 503
    if "401" in err_str or "403" in err_str or "API key" in err_str:
        return "Penyedia AI belum dikonfigurasi atau API key tidak valid. Hubungi administrator.", False, 503
    if providers.is_availability_error(exc):
        return "Penyedia AI tidak dapat dihubungi saat ini. Coba lagi beberapa saat.", True, 503
    return "Terjadi kesalahan pada AI. Coba lagi beberapa saat.", False, 500


def run_agent_control(
    db: Session,
    request: Request,
    payload: dict,
    owner_key: str,
    allowed_features: set[str] | None = None,
) -> tuple[dict, int, dict]:
    """
    AI Controller endpoint.
    Body: { message, page_state, image?, attachment?, session_id? }
    Returns: (result_dict, status_code, extra_headers) - matching legacy's varied
    status codes (429 rate limit, 400 validation, 500 provider error, 200 ok),
    which don't all fit the plain `{"error": ...}` shape our global exception
    handler produces (the rate-limit body in particular carries its own
    intent/message/actions/retry_after shape).
    """
    # ── Rate limiting ────────────────────────────────────────────
    client_ip = _client_ip(request)
    # The viewer is authenticated before owner_key is constructed. Separate
    # accounts behind one proxy do not share the expensive AI quota.
    allowed, rl_msg, retry_after = rate_limiter.check(owner_key or client_ip)
    if not allowed:
        return (
            {
                "intent": "rate_limited",
                "confidence": 0.0,
                "needs_confirmation": False,
                "message": rl_msg,
                "warnings": [],
                "actions": [],
                "retry_after": retry_after,
            },
            429,
            {"Retry-After": str(retry_after)},
        )

    # ── Parse payload ────────────────────────────────────────────
    mode = str(payload.get("mode") or "control").strip().lower()
    message = str(payload.get("message") or "").strip()
    page_state = payload.get("page_state") or {}
    geoai_context = payload.get("context") or {}
    image_b64 = payload.get("image") or None
    attachment = payload.get("attachment") or None
    session_id = payload.get("session_id")
    if session_id is not None and (type(session_id) is not int or not 0 < session_id <= 2**63 - 1):
        return {"error": "Invalid chat session ID"}, 400, {}

    limits = rate_limiter.get_limits()
    max_chars = limits["max_chars"]

    if len(message) > max_chars:
        return (
            {"error": f"Pesan terlalu panjang ({len(message)} karakter, maks {max_chars})."},
            400,
            {},
        )

    if attachment:
        b64_data = attachment.get("b64") or ""
        estimated_mb = len(b64_data) * 0.75 / (1024 * 1024)
        max_mb = limits["max_file_mb"]
        if estimated_mb > max_mb:
            return (
                {"error": f"File terlalu besar ({estimated_mb:.1f} MB, maks {max_mb} MB)."},
                400,
                {},
            )

    if not message and not image_b64 and not attachment:
        return {"error": "message is required"}, 400, {}

    # ── Session management ───────────────────────────────────────
    session: ChatSession | None = None
    if session_id:
        session = db.get(ChatSession, session_id)
        if session is None or session.owner_key != owner_key:
            # Hide whether a foreign session ID exists.
            return {"error": "Chat session not found"}, 404, {}

    # Build history from last 10 messages in this session
    history: list = []
    if session:
        past = session.messages[-10:]
        history = [{"role": m.role, "content": m.content} for m in past]

    # ── AI call ──────────────────────────────────────────────────
    ai_cfg = agentic_ai.load_ai_config()
    try:
        selection = providers.resolve_selection(ai_cfg, payload.get("ai"))
    except providers.SelectionNotAllowed as exc:
        return {"error": str(exc)}, 400, {}

    def _compute(page_state: dict = page_state) -> dict:
        if mode == "geoai":
            # SaveGeo Assistant: grounded tool-calling loop over already-computed
            # results + live hotspot search (see agentic_ai.geoai_with_ai). Screenshot/
            # attachment inputs are UI-automation-mode-only and not passed through here.
            from app.agentic.action_catalog import application_action_catalog, classify_application_intent
            safe_context = dict(geoai_context)
            safe_context["action_catalog"] = application_action_catalog(allowed_features)
            safe_context["runtime"] = {"earth_engine_initialized": bool(getattr(getattr(request.scope.get("app"), "state", None), "ee_initialized", False))}
            safe_context["intent_hint"] = classify_application_intent(message)
            # Catalogs can be needed before the lazily mounted module is opened.
            # Reuse the same admin-managed public provider response as /imagery/providers.
            page_state = dict(page_state)
            ui = dict(page_state.get("ui") or {})
            if allowed_features is None or "app.feature.satellite_exploration" in allowed_features:
                from app.repositories import imagery_provider_repo
                from app.services import imagery_service
                from app.services.imagery_provider_config import effective_settings
                imagery_provider_repo.refresh_cache(db)
                providers = imagery_service.list_providers(effective_settings(db))["providers"]
                scenes = dict(ui.get("scenes") or {})
                scenes["availableProviders"] = list(providers)
                scenes["providers"] = [{"key": key, "name": value.get("name"), "capabilities": value.get("capabilities"),
                                        "configuration_status": value.get("configuration_status")} for key, value in providers.items()]
                ui["scenes"] = scenes
            page_state["ui"] = ui
            results = safe_context.get("results")
            if allowed_features is not None and isinstance(results, dict):
                result_features = {
                    "carbon": "app.feature.carbon_stock",
                    "vegetation": "app.feature.vegetation_indices",
                    "landcover": "app.feature.land_cover",
                    "landcover_transition": "app.feature.land_cover_change",
                    "crop": "app.feature.crop_monitoring",
                    "disaster": "app.feature.disaster_mapping",
                }
                safe_context["results"] = {
                    key: value for key, value in results.items()
                    if key in result_features and result_features[key] in allowed_features
                }
                safe_context["results"]["direct"] = filter_direct_reference_layers(
                    results.get("direct"), allowed_features
                )
            result = geoai_with_ai(
                message, safe_context, db, history, page_state=page_state, allowed_features=allowed_features
            )
        else:
            result = plan_with_ai(message, page_state, image_b64, attachment, history)
        if mode != "geoai" and allowed_features is not None and isinstance(result, dict):
            from app.agentic.agentic_ai import validate_geoai_actions

            safe_actions, access_warnings = validate_geoai_actions(
                result.get("actions"), page_state if isinstance(page_state, dict) else {},
                geoai_context if isinstance(geoai_context, dict) else {}, allowed_features,
            )
            result["actions"] = safe_actions
            if access_warnings:
                result["warnings"] = (result.get("warnings") or []) + access_warnings
        return result

    try:
        result, ai_meta = _run_with_fallback(_compute, ai_cfg, selection)
        result["ai"] = ai_meta
    except _AiCallError as err:
        cause = err.cause
        logger.error("agent_control error (%s): %s", err.provider, _redact_secrets(str(cause), ai_cfg))
        from app.agentic.cost_budget import AICostBudgetError

        if isinstance(cause, AICostBudgetError):
            return (
                {
                    "intent": "rate_limited" if cause.status_code == 429 else "error",
                    "confidence": 0.0,
                    "needs_confirmation": False,
                    "message": str(cause),
                    "warnings": [],
                    "actions": [],
                    "retryable": cause.status_code == 429,
                    "ai": {"provider": err.provider, "model": err.model, "fallback_used": False},
                },
                cause.status_code,
                {"Retry-After": str(cause.retry_after)},
            )
        user_msg, retryable, error_status = _user_error_message(err.provider, cause)
        return (
            {
                "intent": "error",
                "confidence": 0.0,
                "needs_confirmation": False,
                "message": user_msg,
                "warnings": [],
                "actions": [],
                "retryable": retryable,
                "ai": {"provider": err.provider, "model": err.model, "fallback_used": False},
            },
            error_status,
            {},
        )

    # ── Persist messages ─────────────────────────────────────────
    try:
        if session is None:
            # Auto-create session titled from first message
            title = (message or "Percakapan Baru")[:80]
            session = ChatSession(title=title, ip_address=client_ip, owner_key=owner_key)
            db.add(session)
            db.flush()  # get session.id without committing

        # User message
        user_label = message or ("[Screenshot]" if image_b64 else "[File]")
        if attachment and attachment.get("name"):
            user_label = (user_label + f" [{attachment['name']}]").strip()
        db.add(ChatMessage(
            session_id=session.id,
            role="user",
            content=user_label,
            has_image=bool(image_b64),
            file_name=attachment.get("name") if attachment else None,
        ))

        # Assistant message — store full response JSON so history can replay
        # message text + action steps + warnings.
        import json as _json

        assistant_full = _json.dumps({
            "message": result.get("message", ""),
            "actions": result.get("actions", []),
            "warnings": result.get("warnings", []),
            "cards": result.get("cards", []),
        }, ensure_ascii=False)
        db.add(ChatMessage(
            session_id=session.id,
            role="assistant",
            content=assistant_full,
        ))

        session.updated_at = datetime.now(UTC)
        db.commit()
        result["session_id"] = session.id
    except Exception as e:  # noqa: BLE001
        logger.warning("chat history save failed: %s", e)
        db.rollback()

    return result, 200, {}
