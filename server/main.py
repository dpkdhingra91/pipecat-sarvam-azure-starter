"""FastAPI server: RTVI handshake + WebSocket endpoint + health.

Endpoints:
  GET  /health          status + which env vars are wired
  POST /connect         RTVI handshake — returns relative ws_url for the WS
  POST /store-context   save messages for a reconnect (returns sid)
  WS   /ws?sid=<hex>    voice pipeline — one fresh Pipeline per client
  GET  /                serves client/index.html if present (static demo UI)
"""

from __future__ import annotations

import os
import sys
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Query, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel

load_dotenv(override=True)

from server.bot import run_bot  # noqa: E402  (must come after load_dotenv)

# ── Logging ──────────────────────────────────────────────────────────
logger.remove()
logger.add(
    sys.stderr,
    format=(
        "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "[voice-bot] {message}"
    ),
    level=os.environ.get("LOG_LEVEL", "INFO"),
)

REQUIRED_ENV = (
    "SARVAM_API_KEY",
    "AZURE_OPENAI_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT",
)


def _missing_env() -> List[str]:
    return [name for name in REQUIRED_ENV if not os.environ.get(name)]


# ── Session store ────────────────────────────────────────────────────
# In-process. For multi-instance deployments, swap for Redis/PostgreSQL —
# but Pipecat WS sessions are sticky to one process anyway, so a single-
# instance store is the common case.
_sessions: Dict[str, dict] = {}


# ── Pydantic models ──────────────────────────────────────────────────
class ConnectBody(BaseModel):
    """Body of POST /connect.

    `language_code` and `bot_persona` are the only fields the bot core
    actually reads. Everything else is passed through to the system-prompt
    builder via `session_context`.
    """

    # Required-ish
    language_code: str = "en"
    bot_persona: str = "default"  # "tutor" | "support" | "journal" | "default"

    # Optional — passed through to the prompt builder. Add what you need.
    session_id: str = ""
    session_timeout_seconds: int = 900

    # Persona-specific (used by examples). Free-form — add whatever:
    learner_name: Optional[str] = None
    caller_name: Optional[str] = None
    user_name: Optional[str] = None
    company_name: Optional[str] = None
    product_summary: Optional[str] = None

    model_config = {"extra": "allow"}  # pass through any extra fields


class StoreContextBody(BaseModel):
    context: list
    session_context: Optional[dict] = None


# ── App ──────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    missing = _missing_env()
    if missing:
        logger.warning(f"Missing required env vars: {', '.join(missing)}")
    else:
        logger.info("Env loaded — Sarvam + Azure OpenAI pipeline ready")
    yield


app = FastAPI(lifespan=lifespan, title="pipecat-sarvam-azure-starter")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
async def health() -> Dict[str, Any]:
    missing = _missing_env()
    return {
        "status": "ok",
        "ready": not missing,
        "missing_env": missing,
        "pipeline": "sarvam-stt + azure-openai-llm + sarvam-tts",
        "active_sessions": len(_sessions),
    }


@app.post("/store-context")
async def store_context(body: StoreContextBody) -> Dict[str, Any]:
    """Save messages + session context. Returns sid that POST /connect can
    accept (with `?sid=<hex>`) to resume on a fresh WebSocket."""
    sid = uuid.uuid4().hex[:12]
    _sessions[sid] = {
        "messages": body.context,
        "session_context": body.session_context,
    }
    logger.info(f"Stored {len(body.context)} messages for reconnect sid={sid}")
    return {"session_id": sid, "message_count": len(body.context)}


@app.post("/connect")
async def connect(
    body: ConnectBody,
    sid: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """RTVI handshake: accept session params, return WS URL."""

    # Reconnection — sid already has context from POST /store-context.
    if sid and sid in _sessions:
        logger.info(f"Reconnect /connect: sid={sid}")
        return {"ws_url": f"/ws?sid={sid}"}

    # Fresh — store the session params under a new sid.
    session_context = body.model_dump()
    new_sid = uuid.uuid4().hex[:12]
    # Inject the sid back so the bot can log/use it.
    session_context["session_id"] = new_sid
    _sessions[new_sid] = {
        "session_context": session_context,
        "messages": None,
    }

    logger.info(
        f"New /connect: sid={new_sid} persona={body.bot_persona} "
        f"lang={body.language_code} timeout={body.session_timeout_seconds}s"
    )
    return {"ws_url": f"/ws?sid={new_sid}"}


@app.websocket("/ws")
async def ws_endpoint(
    websocket: WebSocket,
    sid: Optional[str] = Query(None),
) -> None:
    await websocket.accept()

    session = _sessions.pop(sid, None) if sid else None

    session_context = None
    initial_messages = None

    if session:
        session_context = session.get("session_context")
        initial_messages = session.get("messages")
        if initial_messages:
            logger.info(
                f"WS — RECONNECT sid={sid} prior_messages={len(initial_messages)}"
            )
        else:
            logger.info(f"WS — FRESH sid={sid}")
    else:
        logger.info("WS — no session context (running with defaults)")

    try:
        await run_bot(
            websocket,
            session_context=session_context,
            initial_messages=initial_messages,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"Pipeline error: {exc}")
    finally:
        logger.info(f"WS handler exiting sid={sid}")


# ── Static client (optional) ─────────────────────────────────────────
_client_dir = os.path.join(os.path.dirname(__file__), "..", "client")
if os.path.isdir(_client_dir):
    app.mount("/", StaticFiles(directory=_client_dir, html=True), name="client")


def main() -> None:
    port = int(os.environ.get("PORT", "7860"))
    logger.info(f"Starting on :{port}")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Server stopped")
        sys.exit(0)
