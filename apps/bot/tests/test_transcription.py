import dataclasses

import pytest

from vmt.services.transcription import (
    ElevenLabsProvider,
    EmptyTranscriptionError,
    GoogleProvider,
    OpenAIProvider,
    get_provider,
)
from vmt.settings import Settings


def _settings(**overrides) -> Settings:
    base = Settings(
        bot_token="token",
        deepl_api_key="deepl",
        deepl_free_api=False,
        elevenlabs_api_key=None,
        openai_api_key=None,
        turso_database_url=None,
        turso_auth_token=None,
        turso_remote_only=False,
        daily_limit_seconds=0.0,
        max_voice_message_duration=60,
        db_path="data/test.db",
    )
    return dataclasses.replace(base, **overrides)


def test_get_provider_prefers_openai_when_key_set():
    provider = get_provider(_settings(openai_api_key="sk-test"))
    assert isinstance(provider, OpenAIProvider)


def test_get_provider_prefers_openai_over_elevenlabs():
    provider = get_provider(
        _settings(openai_api_key="sk-test", elevenlabs_api_key="el-test")
    )
    assert isinstance(provider, OpenAIProvider)


def test_get_provider_uses_elevenlabs_without_openai_key():
    provider = get_provider(_settings(elevenlabs_api_key="el-test"))
    assert isinstance(provider, ElevenLabsProvider)


def test_get_provider_falls_back_to_google_without_any_key():
    provider = get_provider(_settings())
    assert isinstance(provider, GoogleProvider)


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


def test_load_settings_reads_openai_api_key(monkeypatch):
    from vmt.settings import load_settings

    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("DEEPL_API_KEY", "deepl")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert load_settings().openai_api_key == "sk-test"
