"""Tests for the FastAPI application routes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from wyoming.event import Event, async_read_event, async_write_event
from wyoming.info import Describe, Info

from wyoming_openai_gateway.app import create_app
from wyoming_openai_gateway.config import Settings

_DEAD_PORT = 19999

# Valid WAV: 16-bit mono 16000 Hz, 160 samples (10ms) of silence
# Total file = 44 header + 320 data = 364 bytes
# RIFF chunk size = 364 - 8 = 356 (0x164)
# Data chunk size = 320 (0x140)
_WAV_SIZE = 356  # total file size - 8
_WAV_DATA_SIZE = 160 * 2  # 320 bytes

_WAV_SILENCE = (
    b"RIFF"
    + _WAV_SIZE.to_bytes(4, "little")
    + b"WAVE"
    + b"fmt "
    + b"\x10\x00\x00\x00"  # fmt chunk size (16)
    + b"\x01\x00"  # PCM
    + b"\x01\x00"  # mono
    + b"\x80\x3e\x00\x00"  # 16000 Hz
    + (16000 * 1 * 2).to_bytes(4, "little")  # byte rate
    + b"\x02\x00"  # block align (2)
    + b"\x10\x00"  # 16-bit
    + b"data"
    + _WAV_DATA_SIZE.to_bytes(4, "little")
    + b"\x00\x00" * 160  # 160 samples (10 ms at 16 kHz)
)


@asynccontextmanager
async def _fake_wyoming_server(*, respond_with: Event | None = None):
    """Start a minimal loopback Wyoming TCP server for readiness checks."""

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            event = await async_read_event(reader)
            if event is not None and Describe.is_type(event.type):
                reply = respond_with if respond_with is not None else Info().event()
                await async_write_event(reply, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield port


@asynccontextmanager
async def _client_for(settings: Settings):
    transport = ASGITransport(app=create_app(settings))
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# ── Health / Readiness ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_healthz(client):
    """Test the /healthz endpoint returns OK."""
    response = await client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "version" in data


@pytest.mark.asyncio
async def test_readyz_no_wyoming(client):
    """Test the /readyz endpoint returns 503 when no Wyoming server."""
    response = await client.get("/readyz")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "TTS:" in detail
    assert "STT:" in detail


@pytest.mark.asyncio
async def test_readyz_stt_only_ready():
    """Test /readyz succeeds when only STT is configured and reachable."""
    async with _fake_wyoming_server() as stt_port:
        settings = Settings(stt_host="127.0.0.1", stt_port=stt_port)
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "services": {"stt": "ready"}}


@pytest.mark.asyncio
async def test_readyz_stt_only_unreachable():
    """Test /readyz returns 503 when only STT is configured and unreachable."""
    settings = Settings(stt_host="127.0.0.1", stt_port=_DEAD_PORT)
    async with _client_for(settings) as ac:
        response = await ac.get("/readyz")
    assert response.status_code == 503
    assert "STT:" in response.json()["detail"]
    assert "TTS:" not in response.json()["detail"]


@pytest.mark.asyncio
async def test_readyz_tts_only_ready():
    """Test /readyz succeeds when only TTS is configured and reachable."""
    async with _fake_wyoming_server() as tts_port:
        settings = Settings(tts_host="127.0.0.1", tts_port=tts_port)
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "services": {"tts": "ready"}}


@pytest.mark.asyncio
async def test_readyz_tts_only_unreachable():
    """Test /readyz returns 503 when only TTS is configured and unreachable."""
    settings = Settings(tts_host="127.0.0.1", tts_port=_DEAD_PORT)
    async with _client_for(settings) as ac:
        response = await ac.get("/readyz")
    assert response.status_code == 503
    assert "TTS:" in response.json()["detail"]
    assert "STT:" not in response.json()["detail"]


@pytest.mark.asyncio
async def test_readyz_both_ready():
    """Test /readyz succeeds when both TTS and STT are configured and reachable."""
    async with _fake_wyoming_server() as tts_port, _fake_wyoming_server() as stt_port:
        settings = Settings(
            tts_host="127.0.0.1",
            tts_port=tts_port,
            stt_host="127.0.0.1",
            stt_port=stt_port,
        )
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "services": {"tts": "ready", "stt": "ready"}}


@pytest.mark.asyncio
async def test_readyz_both_stt_down():
    """Test /readyz returns 503 when TTS is reachable but STT is unreachable."""
    async with _fake_wyoming_server() as tts_port:
        settings = Settings(
            tts_host="127.0.0.1",
            tts_port=tts_port,
            stt_host="127.0.0.1",
            stt_port=_DEAD_PORT,
        )
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "STT:" in detail
    assert "TTS:" not in detail


@pytest.mark.asyncio
async def test_readyz_both_tts_down():
    """Test /readyz returns 503 when STT is reachable but TTS is unreachable."""
    async with _fake_wyoming_server() as stt_port:
        settings = Settings(
            tts_host="127.0.0.1",
            tts_port=_DEAD_PORT,
            stt_host="127.0.0.1",
            stt_port=stt_port,
        )
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "TTS:" in detail
    assert "STT:" not in detail


@pytest.mark.asyncio
async def test_readyz_neither_configured():
    """Test /readyz returns 503 when neither TTS nor STT is configured."""
    async with _client_for(Settings()) as ac:
        response = await ac.get("/readyz")
    assert response.status_code == 503
    assert "No Wyoming services configured" in response.json()["detail"]


@pytest.mark.asyncio
async def test_readyz_protocol_error():
    """Test /readyz returns 503 when a Wyoming server returns an unexpected event."""
    async with _fake_wyoming_server(respond_with=Event(type="unexpected")) as stt_port:
        settings = Settings(stt_host="127.0.0.1", stt_port=stt_port)
        async with _client_for(settings) as ac:
            response = await ac.get("/readyz")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "STT:" in detail
    assert "Expected Info event" in detail


# ── Voices ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_voices_no_wyoming(client):
    """Test the /v1/voices endpoint returns 503 when no Wyoming server."""
    response = await client.get("/v1/voices")
    assert response.status_code == 503


# ── TTS ─────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tts_missing_body(client):
    """Test POST /v1/audio/speech with missing body returns 422."""
    response = await client.post("/v1/audio/speech", json={})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_tts_invalid_voice(client):
    """Test POST /v1/audio/speech with invalid data."""
    response = await client.post(
        "/v1/audio/speech",
        json={
            "input": "Hello",
            "voice": "test-voice",
            "model": "wyoming",
        },
    )
    # Should fail with 503 since no Wyoming server is available
    assert response.status_code in (422, 503)


# ── STT (Transcriptions) ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stt_transcriptions_no_wyoming(client):
    """Test POST /v1/audio/transcriptions returns 503 when no Wyoming server."""
    response = await client.post(
        "/v1/audio/transcriptions",
        files={"file": ("test.wav", _WAV_SILENCE, "audio/wav")},
        data={"model": "whisper-1"},
    )
    # Should fail with 503 since no Wyoming ASR server is available,
    # or 422 if validation fails first on the file.
    assert response.status_code in (422, 503)


@pytest.mark.asyncio
async def test_stt_transcriptions_missing_file(client):
    """Test POST /v1/audio/transcriptions without a file returns 422."""
    response = await client.post(
        "/v1/audio/transcriptions",
        data={"model": "whisper-1"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_stt_transcriptions_with_language(client):
    """Test POST /v1/audio/transcriptions with language and prompt fields."""
    response = await client.post(
        "/v1/audio/transcriptions",
        files={"file": ("speech.wav", _WAV_SILENCE, "audio/wav")},
        data={
            "model": "whisper-1",
            "language": "en",
            "prompt": "This is a test.",
            "response_format": "json",
            "temperature": "0.2",
        },
    )
    # No Wyoming ASR server, so expect 503 (or 422 on file parse)
    assert response.status_code in (422, 503)


# ── STT (Translations) ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stt_translations_no_wyoming(client):
    """Test POST /v1/audio/translations returns 503 when no Wyoming server."""
    response = await client.post(
        "/v1/audio/translations",
        files={"file": ("test.wav", _WAV_SILENCE, "audio/wav")},
        data={"model": "whisper-1"},
    )
    assert response.status_code in (422, 503)


@pytest.mark.asyncio
async def test_stt_translations_missing_file(client):
    """Test POST /v1/audio/translations without a file returns 422."""
    response = await client.post(
        "/v1/audio/translations",
        data={"model": "whisper-1"},
    )
    assert response.status_code == 422
