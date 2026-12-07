import dataclasses

import pytest

from vmt.services.transcription import (
    ElevenLabsProvider,
    EmptyTranscriptionError,
    GoogleProvider,
    OpenAIProvider,
    get_providers,
    transcribe_with_fallback,
)
from vmt.settings import Settings


def _settings(**overrides) -> Settings:
    base = Settings(
        bot_token="token",
        deepl_api_key="deepl",
        deepl_free_api=False,
        elevenlabs_api_key=None,
        openai_api_key=None,
        transcription_providers=("google",),
        turso_database_url=None,
        turso_auth_token=None,
        turso_remote_only=False,
        daily_limit_seconds=0.0,
        max_voice_message_duration=60,
        db_path="data/test.db",
    )
    return dataclasses.replace(base, **overrides)


def test_get_providers_builds_listed_providers_in_order():
    providers = get_providers(
        _settings(
            openai_api_key="sk-test",
            elevenlabs_api_key="el-test",
            transcription_providers=("elevenlabs", "openai", "google"),
        )
    )
    assert [type(p) for p in providers] == [
        ElevenLabsProvider,
        OpenAIProvider,
        GoogleProvider,
    ]


def test_openai_client_has_explicit_timeout_and_no_sdk_retries():
    provider = OpenAIProvider(api_key="sk-test")
    assert provider._client.timeout == 60.0
    assert provider._client.max_retries == 0


class _StubProvider:
    def __init__(self, name, result):
        self.name = name
        self.calls = 0
        self._result = result

    async def transcribe(self, audio_bytes: bytes) -> str:
        self.calls += 1
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


async def test_fallback_returns_first_provider_result_and_name():
    first = _StubProvider("first", "hello")
    second = _StubProvider("second", "unused")
    assert await transcribe_with_fallback([first, second], b"audio") == (
        "hello",
        "first",
    )
    assert second.calls == 0


async def test_fallback_uses_next_provider_when_first_fails():
    first = _StubProvider("first", RuntimeError("rate limited"))
    second = _StubProvider("second", "hello")
    assert await transcribe_with_fallback([first, second], b"audio") == (
        "hello",
        "second",
    )


async def test_fallback_raises_last_error_when_all_providers_fail():
    first = _StubProvider("first", RuntimeError("first down"))
    second = _StubProvider("second", RuntimeError("second down"))
    with pytest.raises(RuntimeError, match="second down"):
        await transcribe_with_fallback([first, second], b"audio")


async def test_fallback_does_not_try_next_provider_on_empty_transcript():
    first = _StubProvider("first", EmptyTranscriptionError("nothing said"))
    second = _StubProvider("second", "unused")
    with pytest.raises(EmptyTranscriptionError):
        await transcribe_with_fallback([first, second], b"audio")
    assert second.calls == 0


def _fake_client(text):
    from types import SimpleNamespace

    def create(**_kwargs):
        return SimpleNamespace(text=text)

    return SimpleNamespace(
        audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create))
    )


async def test_openai_provider_returns_stripped_text(monkeypatch):
    provider = OpenAIProvider(api_key="sk-test")
    monkeypatch.setattr(provider, "_client", _fake_client("  hello world  "))
    assert await provider.transcribe(b"fake-ogg-bytes") == "hello world"


async def test_openai_provider_raises_on_empty_transcript(monkeypatch):
    provider = OpenAIProvider(api_key="sk-test")
    monkeypatch.setattr(provider, "_client", _fake_client("   "))
    with pytest.raises(EmptyTranscriptionError):
        await provider.transcribe(b"fake-ogg-bytes")
