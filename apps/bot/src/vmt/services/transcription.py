"""speech-to-text providers, all hidden behind one shared shape (transcribe -> text)"""

import asyncio
import io
import logging
from typing import Protocol

import httpx
import pydub
import speech_recognition as sr
from elevenlabs.core.api_error import ApiError

from vmt.services.retry import retry_with_backoff
from vmt.settings import Settings

log = logging.getLogger(__name__)

# status codes worth trying again, rate limited or the server is just having a bad time
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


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
                raise
            log.warning(
                "%s transcription failed, falling back to %s: %s",
                provider.name,
                providers[index + 1].name,
                exc,
            )
    raise AssertionError("unreachable")  # pragma: no cover
