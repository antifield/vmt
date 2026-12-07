"""speech-to-text providers, all hidden behind one shared shape (transcribe -> text)"""

import asyncio
import io
import logging
from typing import Protocol

import httpx
import pydub
import speech_recognition as sr
from elevenlabs.core.api_error import ApiError

from vmt.cache import Cache
from vmt.services.retry import retry_with_backoff
from vmt.settings import Settings

log = logging.getLogger(__name__)

# status codes worth trying again, rate limited or the server is just having a bad time
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

# the key was rejected or isn't allowed to do this, retrying won't help
_AUTH_STATUS_CODES = {401, 403}

# upgrade attempts remembered per run, cleared past this so the set can't grow forever
_MAX_UPGRADE_TRIED = 10_000


class EmptyTranscriptionError(Exception):
    """the provider gave us nothing usable back for this audio"""


class TranscriptionProvider(Protocol):
    name: str

    async def transcribe(self, audio_bytes: bytes) -> str: ...


def _should_retry_elevenlabs(exc: Exception) -> bool:
    # retry rate limits, server hiccups and dropped connections, never bad auth or bad input
    if isinstance(exc, ApiError):
        return exc.status_code is None or exc.status_code in _RETRYABLE_STATUS_CODES
    return isinstance(
        exc, (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError)
    )


def _should_retry_openai(exc: Exception) -> bool:
    # same idea as elevenlabs: retry rate limits and server hiccups, never bad auth
    import openai

    if isinstance(exc, openai.APIStatusError):
        return exc.status_code in _RETRYABLE_STATUS_CODES
    return isinstance(exc, openai.APIConnectionError)


def _is_auth_error(exc: Exception) -> bool:
    # openai's AuthenticationError and PermissionDeniedError are APIStatusErrors too
    import openai

    if isinstance(exc, (ApiError, openai.APIStatusError)):
        return exc.status_code in _AUTH_STATUS_CODES
    return False


def _log_failure(provider: TranscriptionProvider, exc: Exception, doing: str) -> None:
    # a bad key never fixes itself, so it gets error level where someone will see it
    if _is_auth_error(exc):
        log.error(
            "%s rejected our credentials, the api key looks wrong, %s: %s",
            provider.name,
            doing,
            exc,
        )
    else:
        log.warning("%s transcription failed, %s: %s", provider.name, doing, exc)


class OpenAIProvider:
    """openai speech-to-text via the official sdk"""

    name = "openai"

    def __init__(self, api_key: str):
        from openai import OpenAI

        # max_retries=0 because retry_with_backoff handles retries for us
        # the sdk default timeout is 10 minutes, far too long for a voice message
        self._client = OpenAI(api_key=api_key, max_retries=0, timeout=60.0)

    def _transcribe_sync(self, audio_bytes: bytes) -> str:
        # discord voice messages are ogg/opus, the filename tells openai the format
        result = self._client.audio.transcriptions.create(
            model="gpt-4o-transcribe",
            file=("voice-message.ogg", io.BytesIO(audio_bytes)),
        )
        text = getattr(result, "text", None)
        if not text or not text.strip():
            raise EmptyTranscriptionError("OpenAI returned an empty transcript")
        return text.strip()

    async def transcribe(self, audio_bytes: bytes) -> str:
        return await retry_with_backoff(
            lambda: asyncio.to_thread(self._transcribe_sync, audio_bytes),
            should_retry=_should_retry_openai,
            label="openai transcribe",
        )


class ElevenLabsProvider:
    """elevenlabs scribe stt via the official v2 sdk"""

    name = "elevenlabs"

    def __init__(self, api_key: str):
        from elevenlabs import ElevenLabs

        self._client = ElevenLabs(api_key=api_key)

    def _transcribe_sync(self, audio_bytes: bytes) -> str:
        # no language_code means elevenlabs auto-detects the language for us
        result = self._client.speech_to_text.convert(
            model_id="scribe_v1",
            file=io.BytesIO(audio_bytes),
        )
        text = getattr(result, "text", None)
        if not text or not text.strip():
            raise EmptyTranscriptionError("ElevenLabs returned an empty transcript")
        return text.strip()

    async def transcribe(self, audio_bytes: bytes) -> str:
        return await retry_with_backoff(
            lambda: asyncio.to_thread(self._transcribe_sync, audio_bytes),
            should_retry=_should_retry_elevenlabs,
            label="elevenlabs transcribe",
        )


class GoogleProvider:
    """free fallback, google's web speech api via the speechrecognition lib"""

    name = "google"

    def _transcribe_sync(self, audio_bytes: bytes) -> str:
        audio_segment = pydub.AudioSegment.from_file(io.BytesIO(audio_bytes))
        wav_bytes = io.BytesIO()
        audio_segment.export(wav_bytes, format="wav")

        recognizer = sr.Recognizer()
        with sr.AudioFile(wav_bytes) as source:
            audio_data = recognizer.record(source)

        try:
            # speech_recognition wires this method up dynamically, pyright can't see it
            return recognizer.recognize_google(audio_data)  # pyright: ignore[reportAttributeAccessIssue]
        except sr.UnknownValueError as exc:
            raise EmptyTranscriptionError(
                "Google returned an empty transcript"
            ) from exc

    async def transcribe(self, audio_bytes: bytes) -> str:
        # free and fast, so no retry here - one shot is fine
        return await asyncio.to_thread(self._transcribe_sync, audio_bytes)


def _build_provider(name: str, settings: Settings) -> TranscriptionProvider:
    # settings only lists a provider when its key is set, the asserts are for the type checker
    if name == "openai":
        assert settings.openai_api_key
        return OpenAIProvider(settings.openai_api_key)
    if name == "elevenlabs":
        assert settings.elevenlabs_api_key
        return ElevenLabsProvider(settings.elevenlabs_api_key)
    return GoogleProvider()


def get_providers(settings: Settings) -> list[TranscriptionProvider]:
    log.info(
        "Transcription providers, in order: %s",
        ", ".join(settings.transcription_providers),
    )
    return [
        _build_provider(name, settings) for name in settings.transcription_providers
    ]


async def transcribe_with_fallback(
    providers: list[TranscriptionProvider], audio_bytes: bytes
) -> tuple[str, str]:
    """try each provider in order, return (text, name of the provider that worked)

    an empty transcript is an answer, not an outage, so it does not move on to the
    next provider. when every provider fails, the last error is raised
    """
    for index, provider in enumerate(providers):
        try:
            return await provider.transcribe(audio_bytes), provider.name
        except EmptyTranscriptionError:
            raise
        except Exception as exc:
            if index == len(providers) - 1:
                # a bad key on the last provider matters most, it's the one nobody covers
                if _is_auth_error(exc):
                    _log_failure(provider, exc, "no providers left")
                raise
            _log_failure(provider, exc, f"falling back to {providers[index + 1].name}")
    raise AssertionError("unreachable")  # pragma: no cover


async def upgrade_cached_transcript(
    providers: list[TranscriptionProvider],
    cache: Cache,
    checksum: str,
    audio_bytes: bytes,
    duration: float,
    cached_provider: str,
    *,
    tried: set[str],
) -> str | None:
    """retry the top provider for a transcript it didn't make, None if we keep the cached one

    meant to run in the background after the cached transcript was sent. that covers
    fallback transcripts and, after TRANSCRIPTION_PROVIDERS is reordered, every older
    one. on success the cached transcript is replaced and its translations are dropped
    because they were made from the old text. any failure, an empty transcript
    included, leaves the cache alone. tried holds the clips already given a go, so
    each clip costs at most one paid attempt per run
    """
    top = providers[0]
    # with one provider there is no better one to go back to
    if len(providers) < 2 or cached_provider == top.name or checksum in tried:
        return None
    if len(tried) >= _MAX_UPGRADE_TRIED:
        tried.clear()
    tried.add(checksum)
    try:
        text = await top.transcribe(audio_bytes)
    except Exception as exc:
        _log_failure(top, exc, "keeping the cached transcript")
        return None
    # translations go first: if the save then fails, the old transcript is left with
    # none and they're made again from it, never old translations on new text
    try:
        await cache.delete_translations(checksum)
        await cache.store_transcript(checksum, text, top.name, duration)
    except Exception:
        log.exception("could not save the upgraded transcript, keeping the cached one")
        return None
    log.info("upgraded cached transcript from %s to %s", cached_provider, top.name)
    return text
