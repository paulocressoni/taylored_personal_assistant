"""HTTP + WebSocket endpoints for the assistant (M09, checkpointing in M11).

Error-handling policy:
  - WebSocketDisconnect is the only exception we catch in the streaming loop.
    It means "the client left"; there is nothing useful to do.
  - Delivering a CLOSE frame to a client that already vanished is the same
    situation: `application_state` tracks what WE sent, not whether the peer is
    still there, so `close()` can fail after the loop has already ended
    normally. `_close_quietly` treats that as a normal end.
  - Any other exception is unexpected / a bug. We deliberately let it
    propagate so Starlette closes the socket with code 1011 and the server
    logs the real traceback. We never use `except Exception` to convert
    unknown errors into a friendly JSON message.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, MutableMapping
from contextlib import suppress
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from langchain_core.messages import AIMessageChunk, BaseMessage
from starlette.websockets import WebSocketState

from app._version import __version__
from app.api.auth import authorize_ws, require_api_key
from app.api.deps import (
    build_initial_state,
    build_run_config,
    check_ws_rate_limit,
    get_checkpointer,
    get_graph,
    require_rate_limit,
)
from app.api.schemas import (
    ChatRequest,
    ChatResponse,
    HistoryMessage,
    SessionHistoryResponse,
    VoiceStartRequest,
)
from app.core.config import settings
from app.core.observability import enrich_trace, mark_turn_failed, turn_span
from app.core.timing import monotonic_now
from app.graph.constants import ANSWER_NODES
from app.graph.utils import content_to_str, get_last_message
from app.voice.registry import SessionSlots, VoiceProviders
from app.voice.session import Inbound, Outbound, Send, VoiceSession, _FrameClock
from app.voice.wake import WakeWordUnavailable

logger = logging.getLogger(__name__)


class _CloseReason:
    """How a voice session ended, read once when the socket is closed.

    The receive loop is an async generator, so it cannot return a value to the
    handler that drives it. A single-cell holder carries the reason out without
    turning ordinary endings into exceptions. `code` is the RFC 6455 status the
    peer or the transport reported, which is what separates a clean close from
    a vanished connection in a capture.
    """

    __slots__ = ("code", "value")

    def __init__(self, value: str) -> None:
        self.value = value
        self.code: int | None = None


router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness probe for the Docker HEALTHCHECK.

    Returns:
        A dictionary with the health status and the running app version.
    """
    return {"status": "ok", "version": __version__}


@router.post(
    "/chat",
    response_model=ChatResponse,
    dependencies=[Depends(require_api_key), Depends(require_rate_limit)],
)
async def chat(
    payload: ChatRequest,
    graph: Any = Depends(get_graph),  # noqa: B008
) -> ChatResponse:
    """One-shot request/response: run the graph, return the final answer.

    M11: we call ``graph.ainvoke`` (async), matching the async checkpointer.
    The graph nodes are async too, so the event loop is not blocked and a
    request-level timeout can cancel the in-flight provider call. Because
    ``build_run_config`` stamps the session's thread_id into the config, this
    turn is MERGED into the saved history for that session instead of starting
    from scratch.

    Args:
        payload: The request body containing the chat message and session ID.
        graph: The graph instance to use for processing the request.

    Returns:
        A ChatResponse object containing the assistant's reply, resolved
        language, and mode.
    """
    initial = build_initial_state(
        user_input=payload.message,
        session_id=payload.session_id,
        channel="api",
        device_id=payload.device_id,
    )
    config = build_run_config(payload.session_id, channel="api")

    # Build_run_config has stamped session/channel onto the log
    # context, so the lines below (and any logger inside the run) now carry
    # the correlation id.
    logger.info("chat run start")

    # asyncio.timeout cancels THIS coroutine's await. The nodes await
    # model.ainvoke, so cancellation propagates into the in-flight DeepSeek
    # request instead of leaving it running on a worker thread.
    # ROLE_CONFIG[role]["timeout"] (app/core/llm.py) remains the hard per-call
    # bound; this deadline is the coarse request-level safety net.
    try:
        # turn_span() owns the app-root span, so enrich_trace() and
        # mark_turn_failed() have a recording span to write onto. It wraps the
        # timeout on purpose: asyncio.timeout only converts its cancellation into
        # TimeoutError once the body has unwound, so the mark has to be written
        # while the span is still open.
        with turn_span():
            try:
                async with asyncio.timeout(settings.graph_timeout_seconds):
                    # The graph.ainvoke method runs the graph with the initial state
                    # and configuration. It must wait for the async graph to complete
                    # and return the final state (async like the checkpointer).
                    final = await graph.ainvoke(initial, config=config)
            except TimeoutError:
                mark_turn_failed("TimeoutError: graph run timed out", channel="api")
                raise
            except Exception as exc:
                # Mark the span before re-raising so a crash leaves an ERROR trace
                # instead of a clean-looking one; the traceback still propagates.
                mark_turn_failed(f"{type(exc).__name__}: {exc}", channel="api")
                raise
            enrich_trace(final)
    except TimeoutError:
        raise HTTPException(
            status_code=503,
            detail="The assistant took too long. Please try again.",
        )

    # Closing correlation line for this run — both mode/lang land in the
    # JSON/text record alongside session_id.
    logger.info(
        "chat run complete (mode=%s lang=%s)", final.get("mode"), final.get("lang")
    )

    last = get_last_message(final["messages"])

    return ChatResponse(
        reply=content_to_str(last.content),
        lang=final.get("lang"),
        mode=final.get("mode"),
    )


@router.get(
    "/sessions/{session_id}/history",
    response_model=SessionHistoryResponse,
    dependencies=[Depends(require_api_key)],
)
async def get_session_history(
    session_id: str,
    checkpointer: Any = Depends(get_checkpointer),  # noqa: B008
) -> SessionHistoryResponse:
    """Return every persisted message for a session, oldest first.

    Reads the LATEST checkpoint for the thread straight from SQLite. This is
    a debugging/inspection endpoint — the chat routes never call it; they use
    the same checkpointer implicitly through graph.ainvoke/astream_events.

    Args:
        session_id: The thread_id that ties turns into one conversation.
        checkpointer: The app-wide AsyncSqliteSaver (from startup).

    Returns:
        The session's full message history (empty if the session never ran).
    """
    checkpoint_tuple = await checkpointer.aget_tuple(
        {"configurable": {"thread_id": session_id}}
    )
    if checkpoint_tuple is None:
        return SessionHistoryResponse(session_id=session_id, messages=[])

    state = checkpoint_tuple.checkpoint["channel_values"]
    messages = state.get("messages", [])
    return SessionHistoryResponse(
        session_id=session_id,
        messages=[_message_to_history(m) for m in messages],
    )


@router.delete(
    "/sessions/{session_id}",
    dependencies=[Depends(require_api_key)],
)
async def delete_session(
    session_id: str,
    checkpointer: Any = Depends(get_checkpointer),  # noqa: B008
) -> dict[str, Any]:
    """Delete a conversation and all its checkpoints.

    Calls ``checkpointer.adelete_thread``, which removes every checkpoint AND
    pending write for that thread_id from the SQLite store. Deleting a thread
    that never existed is a harmless no-op (zero rows removed), so we don't
    bother returning a 404.

    Args:
        session_id: The thread_id of the conversation to delete.
        checkpointer: The app-wide AsyncSqliteSaver (from startup).

    Returns:
        A small confirmation dict for the client.
    """
    await checkpointer.adelete_thread(session_id)
    return {"session_id": session_id, "deleted": True}


@router.websocket("/ws/chat")
async def chat_ws(websocket: WebSocket) -> None:
    """Token streaming over WebSocket via graph.astream_events(version="v2").

    Args:
        websocket: FastAPI WebSocket object for bi-directional communication.

    Return:
        None. The function handles the WebSocket connection and streams tokens
        to the client until the conversation is complete or the client disconnects.
    """
    graph = websocket.app.state.graph

    # Resolve the presented key BEFORE accepting. The client offers the
    # API key as a Sec-WebSocket-Protocol (subprotocol) token — browsers
    # cannot set headers on a WS handshake but CAN pass subprotocols — with
    # ?api_key= kept as a documented fallback. authorize_ws returns the
    # subprotocol the server must echo: RFC 6455 requires the server to select
    # exactly one of the client's offered subprotocols, otherwise the browser
    # aborts the handshake. So the choice has to be made pre-accept.
    authorized, subprotocol = authorize_ws(websocket)
    await websocket.accept(subprotocol=subprotocol)

    if not authorized:
        # Never log the key itself (BE-09) — only the transport that was used.
        logger.warning(
            "ws auth rejected (transport=%s)",
            "subprotocol" if subprotocol else "query",
        )
        try:
            await websocket.close(code=1008)  # 1008 = Policy Violation
        except WebSocketDisconnect:
            pass  # client vanished while we were rejecting them
        return

    # Per-key rate limit for sockets too (same budget as HTTP — both count
    # against the presented API key). The key is the subprotocol token when
    # that transport was used, else the ?api_key= query value.
    presented_key = subprotocol or websocket.query_params.get("api_key")
    if not check_ws_rate_limit(websocket, presented_key):
        logger.warning("ws rate limit exceeded")
        try:
            await websocket.send_json(
                {"type": "error", "detail": "rate limit exceeded"}
            )
            await websocket.close(code=1013)  # 1013 = Try Again Later
        except WebSocketDisconnect:
            pass  # client vanished while we were reporting the limit
        return

    # BE-09: a WS handler is ONE long-lived task, so log the transport (never
    # the key). The correlation session_id is stamped by build_run_config once
    # the payload below yields a session_id, so later lines carry it too.
    logger.info(
        "ws chat connected (transport=%s)",
        "subprotocol" if subprotocol else "query",
    )

    try:
        # Receive the initial JSON payload from the client and validate it against
        # the ChatRequest schema.
        raw = await websocket.receive_json()
        payload = ChatRequest.model_validate(raw)

    except WebSocketDisconnect:
        # The client disconnected before sending any data.
        # We simply return and do not attempt to send any response.
        return
    except ValueError as exc:
        # receive_json() raises json.JSONDecodeError for malformed JSON, and
        # model_validate raises pydantic ValidationError — both are ValueError
        # subclasses, so one branch covers "I got data I can't use".
        try:
            await websocket.send_json(
                {"type": "error", "detail": f"invalid payload: {exc}"}
            )
            await websocket.close(code=1003)  # 1003 = Unsupported Data
        except WebSocketDisconnect:
            pass
        return

    initial = build_initial_state(
        user_input=payload.message,
        session_id=payload.session_id,
        channel="api",
        device_id=payload.device_id,
    )
    # Build the run configuration with the session ID and channel for telemetry and checkpointing.
    config = build_run_config(payload.session_id, channel="api")

    streamed: list[str] = []
    final_state: dict[str, Any] | None = None
    thinking_sent = False  # send the thinking status exactly once
    completed = False  # True only when the root on_chain_end is seen

    try:
        # turn_span() must wrap the WHOLE stream: our span has to exist before
        # the callback handler creates the run's root chain span, and it stays
        # open long enough for mark_turn_failed() to write onto it. The timeout
        # sits INSIDE the span because asyncio.timeout only converts its
        # cancellation into TimeoutError once the body has unwound.
        with turn_span():
            try:
                # As in POST /chat, the nodes are async, so this timeout
                # cancels the stream and the in-flight model call together.
                # ROLE_CONFIG's per-role timeout remains the hard per-call
                # bound.
                async with asyncio.timeout(settings.graph_timeout_seconds):
                    async for event in graph.astream_events(
                        initial, config=config, version="v2"
                    ):
                        kind = event["event"]

                        # The graph emits "on_chat_model_stream" events for each token chunk
                        # produced by the model.
                        if kind == "on_chat_model_stream":
                            node = event.get("metadata", {}).get("langgraph_node")
                            if node in ANSWER_NODES:
                                chunk = event["data"]["chunk"]
                                if isinstance(chunk, AIMessageChunk):
                                    text = content_to_str(chunk.content)
                                    if text:
                                        streamed.append(text)
                                        await websocket.send_json(
                                            {"type": "token", "content": text}
                                        )

                        # One status frame when the assistant's model call
                        # begins. There is no separate router hop any more.
                        if kind == "on_chat_model_start":
                            node = event.get("metadata", {}).get("langgraph_node")
                            if node == "assistant" and not thinking_sent:
                                thinking_sent = True
                                await websocket.send_json(
                                    {
                                        "type": "status",
                                        "detail": "thinking...",
                                    }
                                )

                        if (
                            kind == "on_chain_end"
                            and event.get("name") == "LangGraph"
                            and not event.get("parent_ids")
                        ):
                            final_state = event["data"]["output"]
                            completed = True
            except WebSocketDisconnect:
                # The client left: that is not a failed run, so do not mark it.
                raise
            except TimeoutError:
                mark_turn_failed("TimeoutError: graph run timed out", channel="api")
                raise
            except Exception as exc:
                mark_turn_failed(f"{type(exc).__name__}: {exc}", channel="api")
                raise

            # The stream is over and no callback span is active any more: stamp
            # the trace while our app-root span is still open. This sits OUTSIDE
            # the loop on purpose — one enrichment per run.
            if final_state is not None:
                enrich_trace(final_state)

    # We only catch WebSocketDisconnect here because it indicates that the client has disconnected.
    except WebSocketDisconnect:
        return

    except TimeoutError:
        # 1013 = "Try Again Later": a transient server-side condition, not a bug.
        try:
            await websocket.send_json({"type": "error", "detail": "timeout"})
            await websocket.close(code=1013)
        except WebSocketDisconnect:
            pass  # client left while we were reporting the timeout
        return

    except Exception:
        # Preserves your policy: never swallow the error. Log it, tell the
        # client best-effort, then re-raise so Starlette closes with 1011.
        logger.exception("graph run failed mid-stream")
        try:
            await websocket.send_json(
                {"type": "error", "detail": "assistant failed mid-stream"}
            )
        except WebSocketDisconnect:
            pass
        raise

    reply = "".join(streamed)
    # If the graph didn't produce any tokens but did produce a final state,
    # extract the last message from the final state to form the reply.

    if not reply and final_state is not None:
        reply = content_to_str(get_last_message(final_state["messages"]).content)

    try:
        # Send a final JSON message indicating the end of the conversation, along with
        # the assistant's reply, resolved language, mode, and completion status.
        await websocket.send_json(
            {
                "type": "done",
                "reply": reply,
                "lang": final_state.get("lang") if final_state else None,
                "mode": final_state.get("mode") if final_state else None,
                "complete": completed,
            }
        )
    except WebSocketDisconnect:
        pass  # client left before receiving the terminal event
    finally:
        await _close_quietly(websocket)


@router.websocket("/ws/voice")
async def voice_ws(websocket: WebSocket) -> None:
    """Always-listening voice socket: PCM frames in, PCM and control frames out.

    The handshake is /ws/chat's (subprotocol key, then a rate limit) plus two
    checks only voice needs: the feature must be configured, and a slot must be
    free, because every socket holds a provider quota and its own ONNX session.

    Args:
        websocket: The WebSocket connection.
    """
    providers: VoiceProviders | None = websocket.app.state.voice_providers
    slots: SessionSlots = websocket.app.state.voice_slots

    authorized, subprotocol = authorize_ws(websocket)
    await websocket.accept(subprotocol=subprotocol)
    if not authorized:
        # Never log the key itself — only the transport that carried it.
        logger.warning(
            "ws voice auth rejected (transport=%s)",
            "subprotocol" if subprotocol else "query",
        )
        await _close_with_error(websocket, "unauthorized", 1008)
        return

    # Checked BEFORE the rate limit so a switched-off feature cannot spend a
    # client's budget, and answered with 1008 rather than 1011: this is policy,
    # not a server fault.
    if providers is None:
        logger.info("voice socket refused: voice is not configured")
        await _close_with_error(websocket, "voice is not enabled", 1008)
        return

    presented_key = subprotocol or websocket.query_params.get("api_key")
    if not check_ws_rate_limit(websocket, presented_key):
        logger.warning("ws voice rate limit exceeded")
        await _close_with_error(websocket, "rate limit exceeded", 1013)
        return

    if not slots.acquire():
        logger.warning(
            "voice socket refused: all %d slots are busy",
            settings.voice_max_sessions,
        )
        await _close_with_error(websocket, "too many voice sessions", 1013)
        return

    try:
        await _serve_voice(websocket, providers)
    finally:
        # Released on every path, including a crash inside the session: a leaked
        # slot would lower the cap for the rest of the process's life.
        slots.release()


async def _serve_voice(websocket: WebSocket, providers: VoiceProviders) -> None:
    """Validate the start frame, then hand the socket to a voice session.

    Args:
        websocket: An accepted, authorized socket.
        providers: The process-wide voice clients.
    """
    message = await _next_message(websocket)
    if message is None:
        logger.info("voice client never sent a start frame")
        return
    if message["type"] == "websocket.disconnect":
        return

    text = message.get("text")
    if text is None:
        await _close_with_error(websocket, "a start frame is required", 1003)
        return
    try:
        start = VoiceStartRequest.model_validate(json.loads(text))
    except ValueError as exc:
        # json.JSONDecodeError and pydantic's ValidationError are both ValueError,
        # so one branch covers "the start frame cannot be used".
        await _close_with_error(websocket, f"invalid start frame: {exc}", 1003)
        return

    # Four states, resolved the same way for every client:
    #   auto   -> the server setting (the satellite sends no field at all)
    #   on     -> refused when the server has no detector; never silently
    #             un-gated, because that would stream ambient audio to a paid STT
    #             while the client believes it is gated
    #   off    -> a declaration that the client may stream ambient audio; refused
    #             when the operator forbids it
    #   manual -> audio the user explicitly started; never gated, never refused,
    #             so the browser keeps working under either policy
    factory = providers.wake_word_factory
    enabled = factory is not None
    if start.wake_word == "on" and not enabled:
        await _close_with_error(
            websocket, "wake word is not enabled on this server", 1008
        )
        return
    if start.wake_word == "off" and not settings.voice_wake_word_allow_opt_out:
        await _close_with_error(websocket, "this server requires the wake word", 1008)
        return
    gated = enabled and start.wake_word in {"auto", "on"}
    wake = factory() if gated and factory is not None else None

    session = VoiceSession(
        graph=websocket.app.state.graph,
        transcriber=providers.transcriber,
        synthesizer=providers.synthesizer,
        vad=providers.vad_factory(),
        send=_ws_send(websocket),
        session_id=start.session_id,
        device_id=start.device_id,
        output_sample_rate=start.output_sample_rate,
        wake=wake,
        wake_phrase=providers.wake_phrase,
    )
    logger.info("voice session starting (output_rate=%d)", start.output_sample_rate)
    reason = _CloseReason("client gone")
    clock = _FrameClock()

    try:
        await session.run(_inbound_frames(websocket, reason, clock), clock=clock)
    except WebSocketDisconnect as exc:
        reason.value = "client gone"
        reason.code = exc.code
        return
    except WakeWordUnavailable:
        # Fail closed by closing: the session has already sent its one error
        # frame, and a detector that raised is not recoverable inside a live
        # socket. Closing is also the only thing the satellite reacts to — it
        # reconnects with backoff and gets a fresh detector.
        reason.value = "wake word unavailable"
        reason.code = 1011
        logger.error("voice wake detector failed; closing with 1011")
        # The session already sent the one error frame that explains this; a second
        # one would arrive after the client has been told the turn failed. Close
        # with 1011 directly so the reason is the close code the satellite acts on.
        await websocket.close(code=1011)
        return
    except Exception as exc:
        # Same policy as the text socket: log it, tell the client best-effort,
        # then re-raise so Starlette closes with 1011.
        reason.value = f"failed ({type(exc).__name__})"
        code = getattr(exc, "code", None)
        reason.code = code if isinstance(code, int) else 1011
        logger.exception("voice session failed")
        try:
            await websocket.send_json({"type": "error", "detail": "voice failed"})
        except WebSocketDisconnect:
            pass
        raise
    finally:
        # ONE line, whatever ended the session: a vanished client used to be
        # visible only as an ASGI traceback, and transport investigations need
        # exactly these fields to be greppable. The stats line is emitted by the
        # session itself, so a failed send cannot suppress it.
        logger.info(
            "voice session closed: %s (code=%s, session=%s)",
            reason.value,
            "none" if reason.code is None else reason.code,
            session.session_label,
        )
        await _close_quietly(websocket)


async def _next_message(websocket: WebSocket) -> MutableMapping[str, Any] | None:
    """Receive one raw ASGI message, or None when the client has gone quiet.

    The idle bound is what stops a vanished client from holding a voice slot (and
    a provider quota) until the operating system notices: the browser streams
    audio continuously and the hardware pings every ~20 s, so silence means the
    client is gone.

    Args:
        websocket: An accepted socket.

    Returns:
        The ASGI message, or None if the client sent nothing for
        `voice_idle_timeout_seconds`.
    """
    try:
        return await asyncio.wait_for(
            websocket.receive(), timeout=settings.voice_idle_timeout_seconds
        )
    except TimeoutError:
        return None


async def _inbound_frames(
    websocket: WebSocket, reason: _CloseReason, clock: _FrameClock
) -> AsyncIterator[Inbound]:
    """Yield the client's frames: raw audio, or a control dict.

    Read through `receive()` rather than `receive_bytes()`/`receive_json()`
    because audio and control frames share one connection and each of those
    helpers rejects the other kind.

    Args:
        websocket: An accepted socket.
        reason: Holder that records why the loop ended, for the close log.
        clock: Stamped immediately after `receive()` returns, before the yield,
            so the session measures network arrival rather than handler time.

    Yields:
        Binary audio frames and parsed control frames. A malformed text frame is
        skipped rather than fatal: one bad frame must not end the conversation.
    """
    while True:
        message = await _next_message(websocket)
        if message is None:
            reason.value = "idle timeout"
            return
        if message["type"] == "websocket.disconnect":
            reason.value = "client gone"
            code = message.get("code")
            reason.code = code if isinstance(code, int) else None
            return
        clock.received_at = monotonic_now()
        audio = message.get("bytes")
        if audio is not None:
            yield audio
            continue
        text = message.get("text")
        if text is None:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("ignoring a voice frame that is not JSON")
            continue
        if isinstance(payload, dict):
            yield payload


def _ws_send(websocket: WebSocket) -> Send:
    """Adapt the socket to the session's `send` contract.

    Args:
        websocket: An accepted socket.

    Returns:
        A callable sending bytes as a binary frame and dicts as JSON. Audio stays
        binary because base64 would add a third to every frame.
    """

    async def send(frame: Outbound) -> None:
        if isinstance(frame, bytes):
            await websocket.send_bytes(frame)
        else:
            await websocket.send_json(frame)

    return send


async def _close_quietly(websocket: WebSocket) -> None:
    """Close a socket, treating an already-vanished peer as a normal end.

    `application_state` records what this server has SENT, not whether the peer
    is still reachable. A client that dropped without a CLOSE frame therefore
    leaves the state at CONNECTED, so an unconditional `close()` in a `finally`
    tries to write to a dead transport and Starlette re-raises that as
    `WebSocketDisconnect(1006)` — outside every `except` that could have handled
    it, which is what turned each ordinary disconnect into an
    "Exception in ASGI application" traceback. `OSError` is kept in the tuple for
    stacks that surface uvicorn's `ClientDisconnected` directly instead of
    converting it in `WebSocket.send()`.

    Args:
        websocket: The socket this handler owns.
    """
    if websocket.application_state != WebSocketState.CONNECTED:
        # A handler above already closed it. Closing twice raises inside
        # Starlette and would overwrite the code that was chosen deliberately.
        return
    with suppress(WebSocketDisconnect, OSError):
        await websocket.close()


async def _close_with_error(websocket: WebSocket, detail: str, code: int) -> None:
    """Tell the client why it is being rejected, then close with `code`.

    Args:
        websocket: The socket to refuse.
        detail: Human-readable reason, sent as an error frame.
        code: RFC 6455 close code.
    """
    try:
        await websocket.send_json({"type": "error", "detail": detail})
        await websocket.close(code=code)
    except WebSocketDisconnect:
        pass  # the client vanished while we were rejecting it


def _message_to_history(message: BaseMessage) -> HistoryMessage:
    """Flatten a BaseMessage into a HistoryMessage for the API response.

    Args:
        message: Any LangChain message (human/ai/tool/system).

    Returns:
        A HistoryMessage with "role" (message.type) and flattened text content.
    """
    return HistoryMessage(role=message.type, content=content_to_str(message.content))
