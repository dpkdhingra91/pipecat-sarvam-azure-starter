"""Pipecat voice pipeline — Sarvam STT + Azure OpenAI LLM + Sarvam TTS.

Per-connection: `run_bot(websocket, session_context, initial_messages)` builds
a fresh pipeline. The system prompt, TTS voice, and STT locale are derived
from `session_context`.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import List, Optional

import httpx
from loguru import logger
from openai import AsyncAzureOpenAI

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    LLMRunFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
# NOTE: we deliberately DO NOT import from `pipecat.turns.user_turn_strategies`.
# That module has a module-level import of `LocalSmartTurnAnalyzerV3`, which
# transitively pulls in torch (~2 GB). On a small VM the container stalls
# for minutes at startup on the first model download. We don't want smart-turn
# (we drive turns from the client) — so we construct the strategies container
# inline from the lightweight external-strategy modules below.
from pipecat.turns.user_mute import AlwaysUserMuteStrategy
from pipecat.turns.user_start import ExternalUserTurnStartStrategy
from pipecat.turns.user_stop import ExternalUserTurnStopStrategy

from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.services.azure.llm import AzureLLMService
from pipecat.services.sarvam.stt import SarvamSTTService
from pipecat.services.sarvam.tts import SarvamTTSService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from server.system_prompts import build_opening_message, build_prompt
from server.voice_config import get_voice_config


# ─────────────────────────────────────────────────────────────────────────
# 1. ResilientAzureLLMService — bounded timeout + bumped retry budget
# ─────────────────────────────────────────────────────────────────────────

LLM_REQUEST_TIMEOUT_S = float(os.environ.get("LLM_REQUEST_TIMEOUT_S", "12.0"))
LLM_CONNECT_TIMEOUT_S = float(os.environ.get("LLM_CONNECT_TIMEOUT_S", "3.0"))
LLM_MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "4"))


class ResilientAzureLLMService(AzureLLMService):
    """AzureLLMService with a bounded HTTP timeout + bumped retry budget.

    Default `max_retries` in the OpenAI SDK is 2; we bump to 4 so a single
    transient Azure stall doesn't kill the bot mid-conversation. Each retry
    respects LLM_REQUEST_TIMEOUT_S, so worst-case latency is bounded at ~60s
    before the SDK gives up.
    """

    def create_client(self, api_key=None, base_url=None, **kwargs):  # noqa: ARG002
        logger.debug(
            f"Azure OpenAI client (timeout={LLM_REQUEST_TIMEOUT_S}s, "
            f"connect={LLM_CONNECT_TIMEOUT_S}s, max_retries={LLM_MAX_RETRIES}) "
            f"endpoint={self._endpoint}"
        )
        return AsyncAzureOpenAI(
            api_key=api_key,
            azure_endpoint=self._endpoint,
            api_version=self._api_version,
            timeout=httpx.Timeout(
                LLM_REQUEST_TIMEOUT_S,
                connect=LLM_CONNECT_TIMEOUT_S,
            ),
            max_retries=LLM_MAX_RETRIES,
        )


# ─────────────────────────────────────────────────────────────────────────
# 2. Inline turn strategies (avoid torch via smart-turn analyzer)
# ─────────────────────────────────────────────────────────────────────────


@dataclass
class _InlineExternalTurnStrategies:
    """Duck-typed replacement for `pipecat.turns.user_turn_strategies.ExternalUserTurnStrategies`.

    LLMUserAggregatorParams only reads `.start` and `.stop` — a plain dataclass
    with those fields satisfies the contract without dragging in the smart-turn
    analyzer chain (which imports torch).
    """

    start: List = field(default_factory=lambda: [ExternalUserTurnStartStrategy()])
    stop: List = field(default_factory=lambda: [ExternalUserTurnStopStrategy()])


# ─────────────────────────────────────────────────────────────────────────
# 3. TurnGate — server-authoritative client-driven turn state machine
# ─────────────────────────────────────────────────────────────────────────

POST_PLAYBACK_GRACE_MS = int(os.environ.get("POST_PLAYBACK_GRACE_MS", "150"))
POST_PLAYBACK_FALLBACK_S = float(os.environ.get("POST_PLAYBACK_FALLBACK_S", "8.0"))


class TurnGate:
    """One gate per connection. Decides when to enable the user's stop button.

    Three inputs gate the "user may speak now" state:
      - playback_drained: client signaled its AudioContext finished playing
        the last scheduled chunk (`client:playback_drained` RTVI message)
      - mic_ready:        client signaled mic stream is producing PCM
        (`client:mic_ready`, sent once)
      - not currently in a bot turn (reset by BotStartedSpeakingFrame)

    On BotStoppedSpeakingFrame we also arm a fallback timer: if
    playback_drained hasn't arrived within POST_PLAYBACK_FALLBACK_S, we
    enable the gate anyway so a dropped client message doesn't hang the
    conversation.
    """

    def __init__(self, session_id: str = ""):
        self.session_id = session_id
        self.user_turn_enabled = False
        self.mic_ready = False
        self.playback_drained = False
        self._fallback_task: Optional[asyncio.Task] = None

    async def maybe_enable(self, rtvi) -> None:
        if self.user_turn_enabled:
            return
        if not (self.playback_drained and self.mic_ready):
            return
        self.user_turn_enabled = True
        if POST_PLAYBACK_GRACE_MS > 0:
            await asyncio.sleep(POST_PLAYBACK_GRACE_MS / 1000)
        logger.info(f"[turn_gate] enabled session={self.session_id}")
        await rtvi.send_server_message({"type": "bot:user_turn_enabled"})

    def reset_for_bot_turn(self) -> None:
        self.user_turn_enabled = False
        self.playback_drained = False
        if self._fallback_task and not self._fallback_task.done():
            self._fallback_task.cancel()
        self._fallback_task = None

    async def arm_fallback_timer(self, rtvi) -> None:
        """Enable the gate after POST_PLAYBACK_FALLBACK_S if client never signals drain."""
        if self._fallback_task and not self._fallback_task.done():
            self._fallback_task.cancel()

        async def _fire():
            try:
                await asyncio.sleep(POST_PLAYBACK_FALLBACK_S)
                if not self.playback_drained:
                    logger.warning(
                        f"[turn_gate] fallback timer fired (no playback_drained in "
                        f"{POST_PLAYBACK_FALLBACK_S}s) session={self.session_id}"
                    )
                    self.playback_drained = True
                    await self.maybe_enable(rtvi)
            except asyncio.CancelledError:
                pass

        self._fallback_task = asyncio.create_task(_fire())


# ─────────────────────────────────────────────────────────────────────────
# 4. BotSpeakingObserver — drives TurnGate from frame stream
# ─────────────────────────────────────────────────────────────────────────


class BotSpeakingObserver(FrameProcessor):
    """Observes BotStartedSpeakingFrame / BotStoppedSpeakingFrame and drives
    the TurnGate. Placed AFTER `ws_transport.output()` so the frames it sees
    match what the client perceives as bot-speaking boundaries.

    The rtvi reference is late-bound: we need to construct the observer before
    the Pipeline (to include it), but task.rtvi only exists after PipelineTask
    is built. Set `self.rtvi` after the task is created.
    """

    def __init__(self, gate: TurnGate):
        super().__init__()
        self._gate = gate
        self.rtvi = None  # late-bound

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if self.rtvi is not None:
            if isinstance(frame, BotStartedSpeakingFrame):
                if direction == FrameDirection.DOWNSTREAM:
                    self._gate.reset_for_bot_turn()
                    try:
                        await self.rtvi.send_server_message(
                            {"type": "bot:user_turn_disabled"}
                        )
                    except Exception:
                        logger.exception("send bot:user_turn_disabled failed")

            elif isinstance(frame, BotStoppedSpeakingFrame):
                if direction == FrameDirection.DOWNSTREAM:
                    await self._gate.arm_fallback_timer(self.rtvi)
                    # Open the user aggregator's window — without this push,
                    # ExternalUserTurnStrategies stays closed and STT output
                    # is ignored.
                    try:
                        await self.push_frame(
                            UserStartedSpeakingFrame(), FrameDirection.UPSTREAM
                        )
                    except Exception:
                        logger.exception("push UserStartedSpeakingFrame failed")

        await self.push_frame(frame, direction)


# ─────────────────────────────────────────────────────────────────────────
# 5. run_bot — build & run the full pipeline for one connection
# ─────────────────────────────────────────────────────────────────────────


async def run_bot(
    websocket_client,
    session_context: Optional[dict] = None,
    initial_messages: Optional[list] = None,
) -> None:
    """Build and run the voice pipeline for a single WebSocket connection.

    Args:
        websocket_client: the accepted FastAPI WebSocket.
        session_context: dict with whatever your /connect endpoint sent —
            language_code, bot_persona, plus persona-specific fields
            (learner_name / caller_name / user_name / company_name / etc.)
        initial_messages: optional list of {"role","content"} messages from
            a previous session — restores conversation on reconnect.
    """
    ctx = session_context or {}
    session_id = ctx.get("session_id", "unknown")
    language_code = ctx.get("language_code", "en")
    session_timeout = int(ctx.get("session_timeout_seconds", 900))  # 15 min default

    voice_cfg = get_voice_config(language_code)
    # Inject language_name into ctx so the prompt builder has it.
    ctx["language_name"] = voice_cfg.language_name

    logger.info(
        f"Building pipeline: session={session_id} persona={ctx.get('bot_persona', 'default')} "
        f"lang={voice_cfg.language_name} voice={voice_cfg.tts_voice} "
        f"timeout={session_timeout}s reconnect={bool(initial_messages)}"
    )

    AUDIO_IN_SR = 16000
    AUDIO_OUT_SR = 24000
    started_at_ts = time.time()

    # ── Transport ────────────────────────────────────────────────────
    ws_transport = FastAPIWebsocketTransport(
        websocket=websocket_client,
        params=FastAPIWebsocketParams(
            serializer=ProtobufFrameSerializer(),
            audio_in_enabled=True,
            audio_in_sample_rate=AUDIO_IN_SR,
            audio_out_enabled=True,
            audio_out_sample_rate=AUDIO_OUT_SR,
            add_wav_header=False,
            session_timeout=session_timeout,
        ),
    )

    # ── Services ─────────────────────────────────────────────────────
    stt = SarvamSTTService(
        api_key=os.environ["SARVAM_API_KEY"],
        model=os.environ.get("SARVAM_STT_MODEL", "saaras:v3"),
        mode="transcribe",
        sample_rate=AUDIO_IN_SR,
        settings=SarvamSTTService.Settings(
            language=voice_cfg.stt_language,
            # Buffer-until-flush mode. Turn boundaries come from the client,
            # not from Sarvam's auto-end-of-speech detection.
            vad_signals=False,
        ),
    )

    llm = ResilientAzureLLMService(
        api_key=os.environ["AZURE_OPENAI_KEY"],
        endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
        model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
        settings=AzureLLMService.Settings(
            model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
        ),
    )

    tts = SarvamTTSService(
        api_key=os.environ["SARVAM_API_KEY"],
        sample_rate=AUDIO_OUT_SR,
        settings=SarvamTTSService.Settings(
            model=os.environ.get("SARVAM_TTS_MODEL", "bulbul:v3"),
            voice=voice_cfg.tts_voice,
            language=voice_cfg.stt_language,
        ),
    )

    # ── Conversation context ─────────────────────────────────────────
    if initial_messages:
        messages = list(initial_messages) + [
            {
                "role": "user",
                "content": (
                    "We got disconnected. Greet the user back briefly and "
                    "continue from where we left off."
                ),
            },
        ]
        logger.info(f"Resuming session={session_id} prior_messages={len(initial_messages)}")
    else:
        system_prompt = build_prompt(ctx)
        opening_message = build_opening_message(ctx)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": opening_message},
        ]
        logger.info(f"Fresh session={session_id} prompt_chars={len(system_prompt)}")

    context = LLMContext(messages)

    # Client-driven turn boundaries. See ExternalUserTurnStrategies note above.
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=_InlineExternalTurnStrategies(),
            user_mute_strategies=[AlwaysUserMuteStrategy()],
        ),
    )

    gate = TurnGate(session_id=session_id)
    bot_speaking_observer = BotSpeakingObserver(gate)

    pipeline = Pipeline(
        [
            ws_transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            ws_transport.output(),
            bot_speaking_observer,
            assistant_aggregator,
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    bot_speaking_observer.rtvi = task.rtvi

    # ── RTVI event handlers ──────────────────────────────────────────

    @task.rtvi.event_handler("on_client_ready")
    async def on_client_ready(rtvi):
        is_reconnect = bool(initial_messages)
        logger.info(f"Client ready: session={session_id} reconnect={is_reconnect}")
        await task.queue_frames([LLMRunFrame()])

    @task.rtvi.event_handler("on_client_message")
    async def on_client_message(rtvi, msg):
        """Drive the turn gate from client RTVI messages."""
        msg_type = getattr(msg, "type", None)
        if msg_type == "client:mic_ready":
            gate.mic_ready = True
            await gate.maybe_enable(rtvi)

        elif msg_type == "client:playback_drained":
            gate.playback_drained = True
            if gate._fallback_task and not gate._fallback_task.done():
                gate._fallback_task.cancel()
            await gate.maybe_enable(rtvi)

        elif msg_type == "client:user_turn_end":
            if not gate.user_turn_enabled:
                logger.warning(
                    f"[turn_gate] ignoring user_turn_end — gate closed session={session_id}"
                )
                return
            gate.user_turn_enabled = False
            # Two frames in order:
            #   1. VADUserStoppedSpeakingFrame → SarvamSTT calls flush(),
            #      forcing the server to transcribe the buffered audio.
            #   2. UserStoppedSpeakingFrame → ExternalUserTurnStopStrategy
            #      sees the stop signal and the aggregator commits the turn.
            await task.queue_frames([
                VADUserStoppedSpeakingFrame(),
                UserStoppedSpeakingFrame(),
            ])

        else:
            logger.debug(f"RTVI client message unhandled: type={msg_type}")

    @ws_transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        logger.info(f"WS connected session={session_id}")

    @ws_transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        duration = round(time.time() - started_at_ts, 1)
        logger.info(f"WS disconnected session={session_id} duration={duration}s")
        await task.cancel()

    @ws_transport.event_handler("on_session_timeout")
    async def on_session_timeout(transport, client):
        logger.info(f"Session timeout ({session_timeout}s) session={session_id}")
        await task.cancel()

    runner = PipelineRunner(handle_sigint=False)
    await runner.run(task)
