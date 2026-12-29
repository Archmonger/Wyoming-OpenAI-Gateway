"""Tests for gateway audio decoding/resampling and Wyoming STT integration."""

from __future__ import annotations

import asyncio
import io
import math
import socket
import struct
import wave
from functools import partial

import pytest
from fastapi import HTTPException, UploadFile
from httpx import ASGITransport, AsyncClient
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.server import AsyncEventHandler, AsyncServer

from wyoming_openai_gateway.app import create_app
from wyoming_openai_gateway.config import Settings
from wyoming_openai_gateway.gateway import _pcm_from_upload


def _make_wav(rate: int, channels: int, duration: float = 0.1, freq: float = 440.0) -> bytes:
    """Build a valid 16-bit PCM WAV file in memory."""
    n_frames = int(rate * duration)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            sample = int(16000 * math.sin(2.0 * math.pi * freq * i / rate))
            frames.extend(struct.pack("<h", sample) * channels)
        wav.writeframes(bytes(frames))
    return buf.getvalue()


def _make_upload(data: bytes, filename: str = "test.wav") -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ── _pcm_from_upload unit tests ────────────────────────────────────────────────


def test_pcm_from_upload_defaults_to_16khz_mono_pcm16():
    """Regression test for #2: 16 kHz mono WAV must stay 16 kHz mono PCM16, not 44.1 kHz stereo."""
    wav = _make_wav(rate=16000, channels=1, duration=0.1)
    pcm, rate, width, channels = _pcm_from_upload(_make_upload(wav))
    assert (rate, width, channels) == (16000, 2, 1)
    assert len(pcm) == 1600 * 2  # 0.1s * 16000 Hz * 2 bytes * 1 ch


def test_pcm_from_upload_resamples_48khz_stereo_to_default():
    """48 kHz stereo WAV is resampled and downmixed to 16 kHz mono PCM16 by default."""
    wav = _make_wav(rate=48000, channels=2, duration=0.1)
    pcm, rate, width, channels = _pcm_from_upload(_make_upload(wav))
    assert (rate, width, channels) == (16000, 2, 1)
    assert len(pcm) == 1600 * 2


def test_pcm_from_upload_upsamples_8khz_mono_to_default():
    """8 kHz mono WAV is upsampled to 16 kHz mono PCM16 by default."""
    wav = _make_wav(rate=8000, channels=1, duration=0.1)
    pcm, rate, width, channels = _pcm_from_upload(_make_upload(wav))
    assert (rate, width, channels) == (16000, 2, 1)
    assert len(pcm) == 1600 * 2


@pytest.mark.parametrize(
    ("target_rate", "target_width", "target_channels"),
    [
        (8000, 2, 1),
        (22050, 2, 2),
        (24000, 1, 1),
        (16000, 4, 1),
    ],
)
def test_pcm_from_upload_custom_sampling_params(target_rate, target_width, target_channels):
    """Caller-specified sampling parameters control decoded rate, width, and channels."""
    wav = _make_wav(rate=48000, channels=2, duration=0.1)
    pcm, rate, width, channels = _pcm_from_upload(
        _make_upload(wav),
        sample_rate=target_rate,
        sample_width=target_width,
        channels=target_channels,
    )
    assert (rate, width, channels) == (target_rate, target_width, target_channels)
    expected_bytes = int(target_rate * 0.1) * target_width * target_channels
    assert abs(len(pcm) - expected_bytes) <= target_width * target_channels


def test_pcm_from_upload_empty_file():
    """Empty upload returns empty bytes with the configured target params."""
    pcm, rate, width, channels = _pcm_from_upload(
        _make_upload(b""), sample_rate=24000, sample_width=4, channels=2
    )
    assert pcm == b""
    assert (rate, width, channels) == (24000, 4, 2)


def test_pcm_from_upload_invalid_audio_raises_400():
    """Corrupt/unsupported audio raises HTTP 400."""
    with pytest.raises(HTTPException) as exc_info:
        _pcm_from_upload(_make_upload(b"not valid audio data"))
    assert exc_info.value.status_code == 400


def test_pcm_from_upload_invalid_params_raise_value_error():
    """Invalid sample_width, sample_rate, or channels raise ValueError."""
    wav = _make_wav(rate=16000, channels=1, duration=0.05)
    with pytest.raises(ValueError, match="sample_width"):
        _pcm_from_upload(_make_upload(wav), sample_width=3)
    with pytest.raises(ValueError, match="sample_rate"):
        _pcm_from_upload(_make_upload(wav), sample_rate=0)
    with pytest.raises(ValueError, match="channels"):
        _pcm_from_upload(_make_upload(wav), channels=0)


# ── End-to-end strict Wyoming ASR server integration tests ─────────────────────


class _StrictAsrHandler(AsyncEventHandler):
    """In-process strict Wyoming ASR handler enforcing exact (rate, width, channels)."""

    def __init__(self, expected: tuple[int, int, int], recorded: list[dict], *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._expected = expected
        self._recorded = recorded
        self._audio = bytearray()
        self._start_fmt: tuple[int, int, int] | None = None
        self._chunk_fmts: set[tuple[int, int, int]] = set()

    async def handle_event(self, event: Event) -> bool:
        if Transcribe.is_type(event.type):
            self._audio.clear()
            self._chunk_fmts.clear()
            return True

        if AudioStart.is_type(event.type):
            start = AudioStart.from_event(event)
            fmt = (start.rate, start.width, start.channels)
            self._start_fmt = fmt
            if fmt != self._expected:
                await self.write_event(
                    Error(
                        text=f"Expected {self._expected}, got {fmt}",
                        code="expected_pcm16_mono_16000",
                    ).event()
                )
                return False
            return True

        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            fmt = (chunk.rate, chunk.width, chunk.channels)
            self._chunk_fmts.add(fmt)
            if fmt != self._expected:
                await self.write_event(
                    Error(text=f"Chunk mismatch {fmt}", code="format_mismatch").event()
                )
                return False
            self._audio.extend(chunk.audio)
            return True

        if AudioStop.is_type(event.type):
            self._recorded.append(
                {
                    "start_fmt": self._start_fmt,
                    "chunk_fmts": set(self._chunk_fmts),
                    "pcm_len": len(self._audio),
                }
            )
            await self.write_event(Transcript(text="strict asr ok").event())
            return True

        return True


async def _run_with_strict_asr(
    expected: tuple[int, int, int],
    settings_kwargs: dict,
    wav_bytes: bytes,
    endpoint: str = "/v1/audio/transcriptions",
):
    port = _free_port()
    recorded: list[dict] = []
    server = AsyncServer.from_uri(f"tcp://127.0.0.1:{port}")
    server_task = asyncio.create_task(
        server.run(partial(_StrictAsrHandler, expected, recorded))
    )
    # Yield briefly so the TCP listener binds before connecting
    await asyncio.sleep(0.05)
    try:
        settings = Settings(stt_host="127.0.0.1", stt_port=port, **settings_kwargs)
        app = create_app(settings)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                endpoint,
                files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                data={"model": "whisper-1"},
            )
        return response, recorded
    finally:
        await server.stop()
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_transcribe_against_strict_16khz_mono_wyoming_server():
    """Default gateway settings satisfy a strict (16000, 2, 1) Wyoming ASR server."""
    for src_rate, src_ch in ((16000, 1), (48000, 2)):
        wav = _make_wav(rate=src_rate, channels=src_ch, duration=0.1)
        response, recorded = await _run_with_strict_asr(
            expected=(16000, 2, 1),
            settings_kwargs={},
            wav_bytes=wav,
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"text": "strict asr ok"}
        assert len(recorded) == 1
        assert recorded[0]["start_fmt"] == (16000, 2, 1)
        assert recorded[0]["chunk_fmts"] == {(16000, 2, 1)}
        assert recorded[0]["pcm_len"] == 1600 * 2


@pytest.mark.asyncio
async def test_transcribe_custom_sampling_settings_end_to_end():
    """Custom STT_SAMPLE_RATE / STT_SAMPLE_WIDTH / STT_CHANNELS flow end-to-end to Wyoming ASR."""
    wav = _make_wav(rate=48000, channels=2, duration=0.1)
    response, recorded = await _run_with_strict_asr(
        expected=(24000, 2, 2),
        settings_kwargs={"stt_sample_rate": 24000, "stt_sample_width": 2, "stt_channels": 2},
        wav_bytes=wav,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"text": "strict asr ok"}
    assert recorded[0]["start_fmt"] == (24000, 2, 2)
    assert recorded[0]["chunk_fmts"] == {(24000, 2, 2)}


@pytest.mark.asyncio
async def test_transcribe_surfaces_wyoming_error_event():
    """When a Wyoming ASR server rejects format with an Error event, the gateway surfaces it."""
    # Use tiny audio so all writes fit in the socket buffer and client reads the Error event cleanly
    wav = _make_wav(rate=16000, channels=1, duration=0.01)
    response, _ = await _run_with_strict_asr(
        expected=(16000, 2, 1),
        settings_kwargs={"stt_sample_rate": 44100, "stt_sample_width": 2, "stt_channels": 2},
        wav_bytes=wav,
    )
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "expected_pcm16_mono_16000" in detail or "Connection" in detail
