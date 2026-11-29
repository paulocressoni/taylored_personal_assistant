"""Tests for the voice session turn loop.

The session is driven through the REAL `EndpointDetector` with a scripted VAD, so
the utterance boundary and barge-in are exercised rather than stubbed. Only the
VAD timings change: one silent window ends a segment instead of the sixteen that
the production default of 500 ms implies.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    BrokenWake,
    FakeChatModel,
    FakeSynthesizer,
    FakeTranscriber,
    ScriptedVad,
    ScriptedWake,
    transcript,
)
from langchain_core.messages import AIMessage, AIMessageChunk
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import SecretStr

from app.core import observability
from app.core.config import settings
from app.core.observability import TURN_TRACE_NAME
from app.graph.graph import build_graph
from app.voice.audio import duration_s, resample_pcm
from app.voice.session import INTERRUPTED_MARKER, VoiceSession
from app.voice.stt import Transcript
from app.voice.tts import PCM_SAMPLE_RATE
from app.voice.vad import WINDOW_BYTES, WINDOW_SAMPLES
from app.voice.wake import WakeWordUnavailable

# Four 32 ms windows: two loud enough to open a segment, two quiet enough to
# close it. The contents are irrelevant — the scripted VAD ignores the audio.
UTTERANCE_PCM = bytes(WINDOW_BYTES * 4)
ONE_WINDOW = bytes(WINDOW_BYTES)
# One probability per window; two segments' worth by default.
VAD_SCRIPT = (0.9, 0.9, 0.1, 0.1) * 2
# Two loud and two quiet windows close one segment; the fifth loud window is a
# bare onset with no segment behind it — a barge-in and nothing more.
BARGE_IN_SCRIPT = (0.9, 0.9, 0.1, 0.1, 0.9)
REPLY = "The kitchen light is now switched on for you."


class Recorder:
    """Async `send` that remembers every frame and can wait for frame counts."""

    def __init__(self) -> None:
        self.frames: list[bytes | dict[str, Any]] = []
        self._counts: dict[str, int] = {}
        self._events: dict[str, asyncio.Event] = {}

    async def __call__(self, frame: bytes | dict[str, Any]) -> None:
        self.frames.append(frame)
        if isinstance(frame, dict):
            kind = frame["type"]
            self._counts[kind] = self._counts.get(kind, 0) + 1
            event = self._events.get(kind)
            if event is not None:
                event.set()

    async def until(self, frame_type: str, count: int = 1) -> None:
        """Block until `count` frames of this type have been sent.

        Counted rather than a single event because a two-turn test has to wait for
        the SECOND answer to finish: the first one's event says nothing about it.
        """
        while self._counts.get(frame_type, 0) < count:
            event = asyncio.Event()
            self._events[frame_type] = event
            await event.wait()

    @property
    def control(self) -> list[dict[str, Any]]:
        """The control frames, in order."""
        return [frame for frame in self.frames if isinstance(frame, dict)]

    @property
    def types(self) -> list[str]:
        """The control frame types, in order."""
        return [frame["type"] for frame in self.control]

    @property
    def audio(self) -> bytes:
        """Every audio frame, concatenated."""
        return b"".join(frame for frame in self.frames if isinstance(frame, bytes))


class FakeGraph:
    """Duck-typed graph: replays scripted events and records its input state.

    It also answers the two checkpointer calls `VoiceSession` makes when a turn
    ends: `aget_state` reports the scripted run as FINISHED (empty `next`), which
    keeps the interrupted-turn repair out of the frame-flow tests below, and
    `aupdate_state` records the write that repair would have made.
    """

    def __init__(self, *events: dict[str, Any]) -> None:
        self._events = events
        self.initial: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    async def astream_events(
        self,
        initial: dict[str, Any],
        config: dict[str, Any] | None = None,
        version: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Record the seeded state, then yield the scripted events."""
        self.initial.append(initial)
        for event in self._events:
            yield event

    async def aget_state(self, config: dict[str, Any] | None = None) -> SimpleNamespace:
        """Report a completed run: the scripted graph leaves no node pending."""
        return SimpleNamespace(values={}, next=())

    async def aupdate_state(
        self,
        config: dict[str, Any],
        values: dict[str, Any],
        as_node: str | None = None,
    ) -> dict[str, Any]:
        """Record a checkpoint write made outside a run."""
        self.updates.append(values)
        return config


class GatedTranscriber:
    """Transcriber that blocks until the test releases it, for barge-in."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[tuple[bytes, str | None]] = []

    async def transcribe(
        self, pcm: bytes, language_hint: str | None = None
    ) -> Transcript:
        """Announce the call, then wait to be released."""
        self.calls.append((pcm, language_hint))
        self.started.set()
        await self.release.wait()
        return transcript("turn on the light")


class AnnouncingTranscriber(FakeTranscriber):
    """`FakeTranscriber` that also signals when it is entered."""

    def __init__(self, *results: Transcript | Exception) -> None:
        super().__init__(*results)
        self.entered = asyncio.Event()

    async def transcribe(
        self, pcm: bytes, language_hint: str | None = None
    ) -> Transcript:
        """Signal, then behave like the fake."""
        self.entered.set()
        return await super().transcribe(pcm, language_hint)


def _lang_event(lang: str) -> dict[str, Any]:
    return {
        "event": "on_chain_end",
        "name": "detect_lang",
        "data": {"output": {"lang": lang}},
        "parent_ids": ["root"],
    }


def _token_event(text: str, node: str = "assistant") -> dict[str, Any]:
    return {
        "event": "on_chat_model_stream",
        "name": "ChatDeepSeek",
        "data": {"chunk": AIMessageChunk(content=text)},
        "metadata": {"langgraph_node": node},
        "parent_ids": ["root"],
    }


def _end_event(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": "on_chain_end",
        "name": "LangGraph",
        "data": {"output": state},
        "parent_ids": [],
    }


def _graph(*events: dict[str, Any]) -> FakeGraph:
    """A graph whose reply is `REPLY` in English."""
    return FakeGraph(_lang_event("en"), _token_event(REPLY), _end_event({}))


def _session(
    graph: Any,
    *,
    transcriber: Any | None = None,
    synthesizer: Any | None = None,
    vad_script: tuple[float, ...] = VAD_SCRIPT,
    output_sample_rate: int = PCM_SAMPLE_RATE,
    wake: Any | None = None,
    wake_phrase: str = "hey jarvis",
) -> tuple[VoiceSession, Recorder]:
    """Build a session wired to fakes, and the recorder collecting its frames."""
    recorder = Recorder()
    session = VoiceSession(
        graph=graph,
        transcriber=transcriber or FakeTranscriber(transcript("turn on the light")),
        synthesizer=synthesizer or FakeSynthesizer(b"\x01\x00"),
        vad=ScriptedVad(*vad_script),
        send=recorder,
        session_id="voice-1",
        output_sample_rate=output_sample_rate,
        wake=wake,
        wake_phrase=wake_phrase,
    )
    return session, recorder


async def _drive(
    session: VoiceSession,
    *frames: bytes | dict[str, Any],
    until: Awaitable[None] | None = None,
) -> None:
    """Feed frames, optionally wait for the turn to finish, then stop.

    `until` is what makes these tests deterministic: the stop frame cancels the
    turn, so a test that wants to observe a turn's effects has to wait for it.
    """

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        for frame in frames:
            yield frame
        if until is not None:
            await until
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)


async def _drive_turns(
    session: VoiceSession,
    *turns: bytes | dict[str, Any],
    recorder: Recorder,
) -> None:
    """Feed one utterance per turn, waiting for each answer before the next.

    Utterances pushed back to back are NOT two turns: the second onset arrives
    while the first answer is still playing, so it is a barge-in and cancels that
    turn. A test about sequential turns therefore has to wait between them.
    """

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        for index, frame in enumerate(turns, start=1):
            yield frame
            await recorder.until("audio_end", index)
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)


@pytest.fixture(autouse=True)
def fast_endpointing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Close a segment after one silent window instead of sixteen.

    The production default is 500 ms of silence, which would turn every test here
    into a VAD rehearsal rather than a session test.
    """
    monkeypatch.setattr(settings, "voice_vad_min_silence_ms", 32)
    monkeypatch.setattr(settings, "voice_vad_min_speech_ms", 32)


async def test_the_session_announces_the_negotiated_rates() -> None:
    session, recorder = _session(_graph())

    await _drive(session)

    assert recorder.control[0] == {
        "type": "ready",
        "input_sample_rate": settings.voice_input_sample_rate,
        "output_sample_rate": PCM_SAMPLE_RATE,
        "format": "pcm_s16le",
        "wake_word": False,
    }


async def test_an_utterance_is_transcribed_answered_and_spoken() -> None:
    transcriber = FakeTranscriber(transcript("turn on the light"))
    session, recorder = _session(_graph(), transcriber=transcriber)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    # Onset is reported before the segment closes — that is what lets the client
    # stop playing the instant somebody speaks.
    assert recorder.types == [
        "ready",
        "speech_start",
        "transcript",
        "token",
        "audio_end",
    ]
    assert recorder.control[2]["text"] == "turn on the light"
    assert recorder.control[3]["content"] == REPLY
    assert recorder.audio == b"\x01\x00"
    # Trailing silence is trimmed before transcription, so the audio sent is
    # shorter than the windows that produced it.
    assert 0 < len(transcriber.calls[0][0]) < len(UTTERANCE_PCM)


async def test_only_answer_node_tokens_reach_the_client() -> None:
    graph = FakeGraph(
        _lang_event("en"),
        _token_event("not an answer", node="detect_lang"),
        _token_event(REPLY),
        _end_event({}),
    )
    session, recorder = _session(graph)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    spoken = [
        frame["content"] for frame in recorder.control if frame["type"] == "token"
    ]
    assert spoken == [REPLY]


async def test_each_sentence_is_synthesized_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "voice_tts_min_chunk_chars", 8)
    graph = FakeGraph(
        _lang_event("en"),
        _token_event("Hello there. How are you?"),
        _end_event({}),
    )
    synthesizer = FakeSynthesizer(b"\x01\x00")
    session, recorder = _session(graph, synthesizer=synthesizer)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert [text for text, _ in synthesizer.requests] == [
        "Hello there.",
        "How are you?",
    ]
    assert recorder.audio == b"\x01\x00\x01\x00"


async def test_the_resolved_language_picks_the_voice() -> None:
    graph = FakeGraph(_lang_event("de"), _token_event(REPLY), _end_event({}))
    synthesizer = FakeSynthesizer(b"\x01\x00")
    session, recorder = _session(graph, synthesizer=synthesizer)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert synthesizer.requests[0][1] == settings.voice_tts_voices["de"]


async def test_the_previous_turn_language_biases_the_next_transcription() -> None:
    graph = FakeGraph(
        _lang_event("de"),
        _token_event(REPLY),
        _end_event({}),
        _lang_event("de"),
        _token_event(REPLY),
        _end_event({}),
    )
    transcriber = FakeTranscriber(transcript("hallo"), transcript("hallo"))
    session, recorder = _session(graph, transcriber=transcriber)

    await _drive_turns(session, UTTERANCE_PCM, UTTERANCE_PCM, recorder=recorder)

    assert transcriber.calls[0][1] is None  # nothing resolved yet
    assert transcriber.calls[1][1] == "de"
    assert graph.initial[1]["stt_lang"] == "de"
    assert graph.initial[1]["channel"] == "voice"


async def test_hinting_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "voice_stt_language_hint", False)
    transcriber = FakeTranscriber(transcript("hallo"), transcript("hallo"))
    graph = FakeGraph(
        _lang_event("de"),
        _token_event(REPLY),
        _end_event({}),
        _lang_event("de"),
        _token_event(REPLY),
        _end_event({}),
    )
    session, recorder = _session(graph, transcriber=transcriber)

    await _drive_turns(session, UTTERANCE_PCM, UTTERANCE_PCM, recorder=recorder)

    assert [hint for _, hint in transcriber.calls] == [None, None]


async def test_a_failed_transcription_reports_an_error_and_stops() -> None:
    failed = Transcript(
        text="", language_hint=None, duration_s=1.0, provider="fake", error="boom"
    )
    session, recorder = _session(_graph(), transcriber=FakeTranscriber(failed))

    await _drive(session, UTTERANCE_PCM, until=recorder.until("error"))

    assert recorder.types == ["ready", "speech_start", "error"]
    assert recorder.audio == b""


async def test_an_empty_transcript_sends_nothing() -> None:
    transcriber = AnnouncingTranscriber(transcript(""))
    session, recorder = _session(_graph(), transcriber=transcriber)

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        yield UTTERANCE_PCM
        # Nothing follows an empty transcript, so there is no frame to wait for;
        # the turn simply must not emit one.
        await transcriber.entered.wait()
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)

    assert len(transcriber.calls) == 1
    assert transcriber.calls[0][0]  # the trimmed segment carried audio
    assert transcriber.calls[0][1] is None
    # `speech_start` still went out: the onset is reported as soon as audio
    # crosses the threshold, before anything knows whether it becomes a turn.
    assert recorder.types == ["ready", "speech_start"]


async def test_a_silent_blip_never_starts_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "voice_vad_min_speech_ms", 200)
    transcriber = FakeTranscriber(transcript("nobody said this"))
    session, recorder = _session(_graph(), transcriber=transcriber)
    # One loud window is 32 ms of speech, well under the 200 ms floor.
    await _drive(session, UTTERANCE_PCM)

    assert transcriber.calls == []
    # The onset frame still went out before the blip was confirmed: holding it
    # back until confirmation would delay interrupting playback.
    assert recorder.types == ["ready", "speech_start"]


async def test_speech_start_cuts_off_the_answer_in_flight() -> None:
    transcriber = GatedTranscriber()
    session, recorder = _session(
        _graph(),
        transcriber=transcriber,
        # A fifth loud window after the first segment: an onset with no segment
        # behind it to become a second turn.
        vad_script=(0.9, 0.9, 0.1, 0.1, 0.9),
    )

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        yield UTTERANCE_PCM
        await transcriber.started.wait()
        yield ONE_WINDOW
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)

    # Two onsets: the one that opened the first segment, and the one that cut the
    # stuck answer off.
    assert recorder.types == ["ready", "speech_start", "speech_start"]
    assert len(transcriber.calls) == 1
    assert recorder.audio == b""


async def test_a_synthesizer_failure_is_reported_and_the_socket_survives() -> None:
    synthesizer = FakeSynthesizer(b"\x01\x00", raise_on=1)
    session, recorder = _session(_graph(), synthesizer=synthesizer)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("error"))

    assert recorder.types == [
        "ready",
        "speech_start",
        "transcript",
        "token",
        "error",
    ]
    assert recorder.audio == b""


async def test_a_16khz_client_gets_the_resampled_audio() -> None:
    payload = bytes(2400)  # 1200 samples at the TTS-native 24 kHz
    synthesizer = FakeSynthesizer(payload)
    session, recorder = _session(
        _graph(), synthesizer=synthesizer, output_sample_rate=16000
    )

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert recorder.audio == resample_pcm(payload, PCM_SAMPLE_RATE, 16000)


def test_an_unsupported_output_rate_is_rejected() -> None:
    with pytest.raises(ValueError, match="output_sample_rate"):
        _session(_graph(), output_sample_rate=44100)


async def test_each_turn_publishes_its_stage_timings() -> None:
    session, recorder = _session(_graph())

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    (timings,) = session.turn_timings
    # All six stages, because a happy turn sets every mark. A missing key would
    # mean a stage silently stopped running rather than merely being slow.
    assert set(timings) == {
        "stt_ms",
        "graph_ttft_ms",
        "tts_ttfb_ms",
        "first_audio_ms",
        "tail_ms",
        "turn_ms",
    }
    assert timings["turn_ms"] >= timings["first_audio_ms"]


# ---------------------------------------------------------------------------
# Barge-in against the REAL compiled graph. The doubles above replay events and
# persist nothing, and this bug lives entirely in what gets persisted — only a
# real graph behind a real saver can show it.
# ---------------------------------------------------------------------------


class GatedChatModel(FakeChatModel):
    """FakeChatModel that announces itself, then blocks until it is released.

    Holding the assistant node open is what makes a barge-in land while the graph
    is still running — the only window where the checkpointer holds the turn's
    HumanMessage but not yet its AIMessage.
    """

    def __init__(
        self, *responses: Any, gate: asyncio.Event, entered: asyncio.Event
    ) -> None:
        super().__init__(*responses)
        self._gate = gate
        self._entered = entered
        self.cancelled = False

    async def ainvoke(self, messages: Any, config: Any = None) -> Any:
        """Signal entry, wait to be released, then answer.

        ``CancelledError`` is recorded and re-raised: the barge-in test can then
        prove the cancellation reached the in-flight model call, not just the
        session wrapper.
        """
        self._entered.set()
        try:
            await self._gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self._next(messages)


async def _persisted(graph: Any, session_id: str = "voice-1") -> list[tuple[str, Any]]:
    """The (role, content) pairs a thread has in the checkpointer, oldest first."""
    snapshot = await graph.aget_state({"configurable": {"thread_id": session_id}})
    return [(message.type, message.content) for message in snapshot.values["messages"]]


async def test_a_barge_in_closes_the_interrupted_turn(
    tmp_path: Path, patch_llm: Any
) -> None:
    """A cancelled turn must not persist a question with no answer.

    LangGraph commits a run's input as its FIRST checkpoint and only commits the
    assistant's AIMessage when that node returns, so cancelling the turn mid-node
    used to leave the thread holding an unanswered question: it showed up in
    `GET /sessions/{id}/history` and was fed back to the model on the next turn.
    """
    gate = asyncio.Event()
    entered = asyncio.Event()
    assistant_model = GatedChatModel(
        AIMessage(content=REPLY), gate=gate, entered=entered
    )
    patch_llm(
        lambda role: (
            assistant_model
            if role in {"assistant", "assistant_voice"}
            else FakeChatModel(AIMessage(content="ok"))
        )
    )

    async with AsyncSqliteSaver.from_conn_string(
        str(tmp_path / "checkpoints.sqlite")
    ) as saver:
        graph = build_graph(checkpointer=saver)
        session, recorder = _session(graph, vad_script=BARGE_IN_SCRIPT)

        async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
            yield UTTERANCE_PCM
            # Let the assistant get inside the graph, so the onset below cancels a
            # running turn rather than a turn that never started.
            await asyncio.wait_for(entered.wait(), timeout=5)
            yield ONE_WINDOW
            yield {"type": "stop"}

        try:
            await asyncio.wait_for(session.run(stream()), timeout=5)
        finally:
            # Release the node thread the cancellation left blocked.
            gate.set()
        # Give a late write from the dead run every chance to land: if one could,
        # the assertion below would not be trustworthy.
        await asyncio.sleep(0.1)

        # Two onsets and no `audio_end`: the answer really was cut off in flight.
        assert recorder.types == [
            "ready",
            "speech_start",
            "transcript",
            "speech_start",
        ]
        # The cancellation reached the async model call itself, not just the
        # session wrapper; otherwise barge-in would keep paying for the reply.
        assert assistant_model.cancelled is True
        assert await _persisted(graph) == [
            ("human", "turn on the light"),
            ("ai", INTERRUPTED_MARKER),
        ]


async def test_a_completed_turn_is_left_alone(tmp_path: Path, patch_llm: Any) -> None:
    """A turn that reached the graph's END gets no interruption marker."""
    patch_llm(lambda role: FakeChatModel(AIMessage(content=REPLY)))

    async with AsyncSqliteSaver.from_conn_string(
        str(tmp_path / "checkpoints.sqlite")
    ) as saver:
        graph = build_graph(checkpointer=saver)
        session, recorder = _session(graph)

        await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

        assert recorder.types[-1] == "audio_end"
        assert await _persisted(graph) == [
            ("human", "turn on the light"),
            ("ai", REPLY),
        ]


class SpanRecorder:
    """Langfuse stand-in that records the observations a turn opens.

    Only the stage spans are interesting here, so the app-root write is swallowed
    rather than modelled — the point is that the stage spans EXIST and nest.
    """

    def __init__(self) -> None:
        self.spans: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    @contextmanager
    def start_as_current_observation(
        self, **attributes: Any
    ) -> Iterator[SimpleNamespace]:
        """Record the span, then surrender the attributes written onto it."""
        written: list[dict[str, Any]] = []
        span = SimpleNamespace(update=lambda **values: written.append(values))
        self.spans.append((attributes["name"], attributes, written))
        yield span

    def update_current_span(self, **attributes: Any) -> None:
        """Accept the app-root writes without failing: this fake ignores them."""

    @property
    def names(self) -> list[str]:
        """The observation names, in the order they were opened."""
        return [name for name, _, _ in self.spans]

    def written(self, name: str) -> list[dict[str, Any]]:
        """Every set of attributes written onto the spans with this name."""
        return [values[0] for span, _, values in self.spans if span == name and values]

    def opened(self, name: str) -> list[dict[str, Any]]:
        """The constructor attributes of every span with this name."""
        return [attributes for span, attributes, _ in self.spans if span == name]


@contextmanager
def _no_propagation(**attributes: Any) -> Iterator[None]:
    """Stand-in for `propagate_attributes`, which needs a running SDK."""
    yield


async def test_a_voice_turn_draws_one_stt_span_and_a_tts_span_per_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "voice_tts_min_chunk_chars", 8)
    recorder = SpanRecorder()
    monkeypatch.setattr(observability, "_get_client", lambda: recorder)
    monkeypatch.setattr(observability, "propagate_attributes", _no_propagation)
    monkeypatch.setattr(observability.settings, "langfuse_enabled", True)
    monkeypatch.setattr(
        observability.settings, "langfuse_public_key", SecretStr("pk-lf-test")
    )
    monkeypatch.setattr(
        observability.settings, "langfuse_secret_key", SecretStr("sk-lf-test")
    )
    graph = FakeGraph(
        _lang_event("en"),
        _token_event("Hello there. How are you?"),
        _end_event({}),
    )
    synthesizer = FakeSynthesizer(b"\x01\x00")
    transcriber = FakeTranscriber(transcript("turn on the light"))
    session, frames = _session(graph, transcriber=transcriber, synthesizer=synthesizer)

    await _drive(session, UTTERANCE_PCM, until=frames.until("audio_end"))

    # The turn span is opened first, so the stage spans nest under it.
    assert recorder.names == [TURN_TRACE_NAME, "stt", "tts", "tts"]
    assert len(synthesizer.requests) == 2

    # The span's input describes the audio that was actually submitted: the
    # endpointer trims the trailing silence before handing the utterance over, so
    # the captured windows are NOT the length to report.
    (stt_input,) = recorder.opened("stt")
    (submitted, _) = transcriber.calls[0]
    expected_audio_ms = duration_s(submitted, settings.voice_input_sample_rate) * 1000.0
    assert stt_input["input"] == f"lang=auto audio_ms={expected_audio_ms:.1f}"

    (stt_written,) = recorder.written("stt")
    assert stt_written["output"] == "turn on the light"
    assert stt_written["metadata"]["provider"] == "fake"
    assert stt_written["metadata"]["model"] == settings.voice_stt_model

    # One span per sentence, numbered in speaking order, each describing the
    # bytes that sentence's synthesis actually produced.
    tts_written = recorder.written("tts")
    assert [values["metadata"]["index"] for values in tts_written] == ["1", "2"]
    assert [values["metadata"]["model"] for values in tts_written] == [
        settings.voice_tts_model
    ] * 2
    assert [values["metadata"]["bytes"] for values in tts_written] == [
        str(len(b"\x01\x00"))
    ] * 2


# --- the wake gate ----------------------------------------------------------


async def test_a_gated_session_ignores_an_utterance_without_the_phrase() -> None:
    graph = _graph()
    session, recorder = _session(graph, wake=ScriptedWake(0.0))

    await _drive(session, UTTERANCE_PCM)

    # Nothing was forwarded: no onset for the client to flush on, no turn, no
    # transcription. This is the TV case, and it is the whole point of the gate.
    assert recorder.types == ["ready"]
    assert graph.initial == []


async def test_a_gated_session_answers_a_one_breath_command() -> None:
    graph = _graph()
    session, recorder = _session(
        graph,
        transcriber=FakeTranscriber(
            transcript("Hey Jarvis, what is the capital of France?")
        ),
        wake=ScriptedWake(0.9),
    )

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert recorder.types == [
        "ready",
        "speech_start",
        "transcript",
        "token",
        "audio_end",
    ]
    # The phrase is stripped before the client and the graph see the transcript.
    assert recorder.control[2]["text"] == "what is the capital of France?"
    assert graph.initial[0]["messages"][0].content == "what is the capital of France?"


async def test_a_gated_session_logs_an_accepted_turn_with_its_wake_lead(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`docs/voice.md` counts the gate from this line and the rejection line."""
    session, recorder = _session(
        _graph(),
        transcriber=FakeTranscriber(transcript("Hey Jarvis, what time is it?")),
        wake=ScriptedWake(0.9),
    )

    with caplog.at_level(logging.INFO, logger="app.voice.session"):
        await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert "voice turn accepted (wake_lead=" in caplog.text


async def test_a_gated_session_logs_a_rejection_with_since_arm(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, recorder = _session(_graph(), wake=ScriptedWake(0.0))

    with caplog.at_level(logging.INFO, logger="app.voice.session"):
        await _drive(session, UTTERANCE_PCM)

    assert recorder.types == ["ready"]
    assert "voice turn ignored: no wake word (speech=" in caplog.text


async def test_a_bare_wake_word_skips_stt_and_runs_no_turn() -> None:
    graph = _graph()
    transcriber = FakeTranscriber(transcript("Hey, Jarvis."))
    session, recorder = _session(
        graph,
        transcriber=transcriber,
        # The detection sits at the end of the two speech windows, so no VAD
        # speech follows it: this is the bare phrase, not a one-breath command.
        wake=ScriptedWake(0.9, offset=2 * WINDOW_SAMPLES),
    )

    await _drive(session, UTTERANCE_PCM)

    assert recorder.types == ["ready", "speech_start"]
    # The whole point: no paid transcription for a phrase with no command.
    assert transcriber.calls == []
    assert graph.initial == []
    # A wake-only turn is not a turn: it must not be averaged into latency.
    assert session.turn_timings == []


async def test_a_bare_wake_with_a_phrase_tail_skips_stt() -> None:
    graph = _graph()
    transcriber = FakeTranscriber(transcript("Hey, Jarvis."))
    # The live device measured a 118 ms phrase tail: the detection hop ends
    # while the final phoneme still has one VAD-active window. A synthetic
    # negative offset is the equivalent here; a 32 ms tolerance would fail.
    session, recorder = _session(
        graph,
        transcriber=transcriber,
        wake=ScriptedWake(0.9, offset=2 * WINDOW_SAMPLES - 1888),
    )

    await _drive(session, UTTERANCE_PCM)

    assert recorder.types == ["ready", "speech_start"]
    assert transcriber.calls == []
    assert graph.initial == []


async def test_a_cancel_phrase_does_not_reach_the_graph() -> None:
    graph = _graph()
    session, recorder = _session(
        graph,
        transcriber=FakeTranscriber(transcript("Hey Jarvis, stop")),
        wake=ScriptedWake(0.9),
    )

    await _drive(session, UTTERANCE_PCM)

    assert "transcript" not in recorder.types
    assert graph.initial == []
    assert session.turn_timings == []


async def test_the_phrase_is_stripped_from_a_multi_word_command() -> None:
    graph = _graph()
    session, recorder = _session(
        graph,
        transcriber=FakeTranscriber(transcript("Hey Jarvis,   turn on the light")),
        wake=ScriptedWake(0.9),
    )

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert recorder.control[2]["text"] == "turn on the light"


async def test_an_ungated_session_still_answers_without_any_detection() -> None:
    graph = _graph()
    session, recorder = _session(graph)

    await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end"))

    assert recorder.control[0]["wake_word"] is False
    assert "transcript" in recorder.types
    assert len(graph.initial) == 1


class SlowGraph(FakeGraph):
    """A graph that starts a turn and then waits, so a turn stays in flight."""

    def __init__(self) -> None:
        super().__init__(_lang_event("en"), _token_event(REPLY), _end_event({}))
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def astream_events(
        self,
        initial: dict[str, Any],
        config: dict[str, Any] | None = None,
        version: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Record the input, announce the turn, then wait to be released."""
        self.initial.append(initial)
        self.entered.set()
        await self.release.wait()
        for event in self._events:
            yield event


async def test_noise_during_an_answer_sends_no_frame_and_cancels_nothing() -> None:
    graph = SlowGraph()
    # One detection arms the permit, which the command then consumes.
    session, recorder = _session(graph, wake=ScriptedWake(0.9, 0.0))

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        yield UTTERANCE_PCM
        await asyncio.wait_for(graph.entered.wait(), timeout=2)
        # Room noise mid-answer: an onset while no permit is open.
        yield bytes(WINDOW_BYTES)
        await asyncio.sleep(0.01)
        graph.release.set()
        await recorder.until("audio_end")
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)

    # Exactly one onset — the phrase's own — and the answer finished.
    assert recorder.types.count("speech_start") == 1
    assert recorder.types[-1] == "audio_end"


async def test_the_wake_word_interrupts_an_answer() -> None:
    graph = SlowGraph()
    session, recorder = _session(graph, wake=ScriptedWake(0.9, 0.9))

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        yield UTTERANCE_PCM
        await asyncio.wait_for(graph.entered.wait(), timeout=2)
        # "Hey Jarvis, stop" while the answer is playing.
        yield bytes(WINDOW_BYTES * 2)
        await asyncio.sleep(0.05)
        yield {"type": "stop"}

    await asyncio.wait_for(session.run(stream()), timeout=2)

    assert recorder.types.count("speech_start") == 2
    # The turn was cancelled before it could finish: no audio_end was sent.
    assert "audio_end" not in recorder.types


async def test_a_detector_failure_sends_one_error_frame_and_raises() -> None:
    graph = _graph()
    session, recorder = _session(graph, wake=BrokenWake())

    with pytest.raises(WakeWordUnavailable):
        await _drive(session, UTTERANCE_PCM)

    errors = [frame for frame in recorder.control if frame["type"] == "error"]
    assert [frame["detail"] for frame in errors] == ["wake word unavailable"]
    assert graph.initial == []


async def test_the_stats_line_counts_a_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    session, recorder = _session(_graph())

    with caplog.at_level(logging.INFO, logger="app.voice.session"):
        await _drive(session, UTTERANCE_PCM, until=recorder.until("audio_end", 1))

    stats = [
        r.getMessage()
        for r in caplog.records
        if r.name == "app.voice.session" and "voice session stats:" in r.getMessage()
    ]
    assert stats
    line = stats[-1]
    assert "session=voice-1" in line
    assert "rx_audio_frames=1" in line
    assert "turns=1" in line
    assert "tx_audio_frames=" in line
    assert "tx_control_frames=" in line
    assert "tx_audio_failed=0" in line


async def test_the_periodic_stats_line_is_cumulative_and_stops(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.voice.session.STATS_INTERVAL_S", 0.01)
    session, _recorder = _session(FakeGraph())

    async def stream() -> AsyncIterator[bytes | dict[str, Any]]:
        yield ONE_WINDOW
        await asyncio.sleep(0.05)
        yield {"type": "stop"}

    with caplog.at_level(logging.INFO, logger="app.voice.session"):
        await asyncio.wait_for(session.run(stream()), timeout=2)
        while_count = len(
            [r for r in caplog.records if "voice session stats:" in r.getMessage()]
        )
        await asyncio.sleep(0.05)
        after = len(
            [r for r in caplog.records if "voice session stats:" in r.getMessage()]
        )

    assert while_count >= 2
    assert after == while_count


def test_active_gaps_ignore_completed_turns_and_record_a_two_second_stall() -> None:
    session, _recorder = _session(FakeGraph())
    session._turn = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]

    session._note_audio_arrival(b"", 1.0)
    session._note_audio_arrival(b"", 1.02)
    session._note_audio_arrival(b"", 3.02)

    assert session._stats.gaps_gt_1s == 1
    assert session._stats.max_gap_s == pytest.approx(2.0)

    session._turn = SimpleNamespace(done=lambda: True)  # type: ignore[assignment]
    session._note_audio_arrival(b"", 8.02)

    assert session._stats.gaps_gt_1s == 1
    assert session._stats.max_gap_s == pytest.approx(2.0)


async def test_a_failed_audio_send_is_counted() -> None:
    async def broken_send(frame: bytes | dict[str, Any]) -> None:
        raise RuntimeError("transport is gone")

    session = VoiceSession(
        graph=FakeGraph(),
        transcriber=FakeTranscriber(transcript("hello")),
        synthesizer=FakeSynthesizer(b"\x01\x00"),
        vad=ScriptedVad(0.9),
        send=broken_send,
        session_id="voice-1",
    )

    with pytest.raises(RuntimeError, match="transport is gone"):
        await session._send(b"\x00\x00")

    assert session._stats.tx_audio_failed == 1
    assert session._stats.tx_audio_frames == 0
