import dataclasses
import logging

import httpx
import pytest
from elevenlabs.core.api_error import ApiError

from vmt.cache import Cache, checksum_of
from vmt.services.transcription import (
    ElevenLabsProvider,
    EmptyTranscriptionError,
    GoogleProvider,
    OpenAIProvider,
    get_providers,
    transcribe_with_fallback,
    upgrade_cached_transcript,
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


def _openai_status_error(cls, status_code):
    request = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    response = httpx.Response(status_code, request=request)
    return cls("nope", response=response, body=None)


def _auth_errors():
    import openai

    return [
        ApiError(status_code=401, body="bad key"),
        ApiError(status_code=403, body="not allowed"),
        _openai_status_error(openai.AuthenticationError, 401),
        _openai_status_error(openai.PermissionDeniedError, 403),
        _openai_status_error(openai.APIStatusError, 401),
    ]


@pytest.mark.parametrize("error_index", range(5))
async def test_fallback_logs_auth_failures_as_errors(caplog, error_index):
    first = _StubProvider("first", _auth_errors()[error_index])
    second = _StubProvider("second", "hello")
    with caplog.at_level(logging.WARNING):
        result = await transcribe_with_fallback([first, second], b"audio")
    assert result == ("hello", "second")
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "key looks wrong" in record.getMessage()


async def test_fallback_logs_other_failures_as_warnings(caplog):
    first = _StubProvider("first", ApiError(status_code=500, body="boom"))
    second = _StubProvider("second", "hello")
    with caplog.at_level(logging.WARNING):
        await transcribe_with_fallback([first, second], b"audio")
    [record] = caplog.records
    assert record.levelno == logging.WARNING


async def _cached(db, provider="second"):
    cache = Cache(db)
    checksum = checksum_of(b"audio")
    await cache.store_transcript(checksum, "old text", provider, 4.0)
    await cache.store_translation(checksum, "DE", "alter text")
    return cache, checksum


async def test_upgrade_replaces_transcript_and_clears_translations(db):
    cache, checksum = await _cached(db)
    first = _StubProvider("first", "better text")
    second = _StubProvider("second", "unused")

    text = await upgrade_cached_transcript(
        [first, second], cache, checksum, b"audio", 4.0, "second", tried=set()
    )

    assert text == "better text"
    assert await cache.get_transcript(checksum) == ("better text", "first")
    assert await cache.get_translation(checksum, "DE") is None


@pytest.mark.parametrize(
    "error", [RuntimeError("down"), EmptyTranscriptionError("nothing said")]
)
async def test_upgrade_failure_keeps_cached_transcript(db, error):
    cache, checksum = await _cached(db)
    first = _StubProvider("first", error)
    second = _StubProvider("second", "unused")

    text = await upgrade_cached_transcript(
        [first, second], cache, checksum, b"audio", 4.0, "second", tried=set()
    )

    assert text is None
    assert await cache.get_transcript(checksum) == ("old text", "second")
    assert await cache.get_translation(checksum, "DE") == "alter text"


async def test_upgrade_failure_with_bad_key_logs_error(db, caplog):
    cache, checksum = await _cached(db)
    first = _StubProvider("first", ApiError(status_code=401, body="bad key"))
    second = _StubProvider("second", "unused")
    with caplog.at_level(logging.WARNING):
        await upgrade_cached_transcript(
            [first, second], cache, checksum, b"audio", 4.0, "second", tried=set()
        )
    [record] = caplog.records
    assert record.levelno == logging.ERROR


async def test_upgrade_skips_top_provider_hits(db):
    cache, checksum = await _cached(db, provider="first")
    first = _StubProvider("first", "unused")
    second = _StubProvider("second", "unused")

    text = await upgrade_cached_transcript(
        [first, second], cache, checksum, b"audio", 4.0, "first", tried=set()
    )

    assert text is None
    assert first.calls == 0
    assert await cache.get_translation(checksum, "DE") == "alter text"


async def test_upgrade_skips_single_provider_setups(db):
    cache, checksum = await _cached(db, provider="elevenlabs")
    only = _StubProvider("google", "unused")

    text = await upgrade_cached_transcript(
        [only], cache, checksum, b"audio", 4.0, "elevenlabs", tried=set()
    )

    assert text is None
    assert only.calls == 0


async def test_upgrade_is_tried_once_per_clip(db):
    cache, checksum = await _cached(db)
    first = _StubProvider("first", RuntimeError("down"))
    second = _StubProvider("second", "unused")
    tried: set[str] = set()

    for _ in range(2):
        await upgrade_cached_transcript(
            [first, second], cache, checksum, b"audio", 4.0, "second", tried=tried
        )

    assert first.calls == 1


@pytest.mark.parametrize("broken_step", ["delete_translations", "store_transcript"])
async def test_upgrade_save_failure_never_mixes_old_and_new(
    db, monkeypatch, caplog, broken_step
):
    cache, checksum = await _cached(db)

    async def broken(*args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(cache, broken_step, broken)

    with caplog.at_level(logging.WARNING):
        text = await upgrade_cached_transcript(
            [_StubProvider("first", "better text"), _StubProvider("second", "unused")],
            cache,
            checksum,
            b"audio",
            4.0,
            "second",
            tried=set(),
        )

    assert text is None
    assert await cache.get_transcript(checksum) == ("old text", "second")
    # the old transcript keeps its own translation or has none, never the reverse
    assert await cache.get_translation(checksum, "DE") in ("alter text", None)
    [record] = caplog.records
    assert "could not save the upgraded transcript" in record.getMessage()


async def test_upgrade_tried_is_cleared_when_full(db, monkeypatch):
    monkeypatch.setattr("vmt.services.transcription._MAX_UPGRADE_TRIED", 2)
    cache, checksum = await _cached(db)
    tried = {"a", "b"}

    await upgrade_cached_transcript(
        [_StubProvider("first", "better text"), _StubProvider("second", "unused")],
        cache,
        checksum,
        b"audio",
        4.0,
        "second",
        tried=tried,
    )

    assert tried == {checksum}


async def test_fallback_logs_bad_key_on_the_last_provider(caplog):
    only = _StubProvider("only", ApiError(status_code=401, body="bad key"))
    with caplog.at_level(logging.WARNING), pytest.raises(ApiError):
        await transcribe_with_fallback([only], b"audio")
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "key looks wrong" in record.getMessage()
