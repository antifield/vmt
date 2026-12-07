import pytest

from vmt.settings import SettingsError, load_settings


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    # stop a developer .env from leaking into these tests
    monkeypatch.setattr("vmt.settings.load_dotenv", lambda: None)
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("DEEPL_API_KEY", "deepl")
    for name in ("OPENAI_API_KEY", "ELEVENLABS_API_KEY", "TRANSCRIPTION_PROVIDERS"):
        monkeypatch.delenv(name, raising=False)


def test_load_settings_reads_openai_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert load_settings().openai_api_key == "sk-test"


def test_providers_unset_without_keys_uses_google():
    assert load_settings().transcription_providers == ("google",)


def test_providers_unset_with_elevenlabs_key_uses_elevenlabs_only(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    assert load_settings().transcription_providers == ("elevenlabs",)


def test_providers_unset_ignores_openai_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert load_settings().transcription_providers == ("google",)


def test_providers_list_keeps_order_and_normalises_names(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test")
    monkeypatch.setenv("TRANSCRIPTION_PROVIDERS", " ElevenLabs, openai ,google")
    assert load_settings().transcription_providers == (
        "elevenlabs",
        "openai",
        "google",
    )


def test_providers_list_skips_providers_without_a_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("TRANSCRIPTION_PROVIDERS", "elevenlabs,openai,google")
    assert load_settings().transcription_providers == ("openai", "google")


def test_providers_list_with_unknown_name_is_an_error(monkeypatch):
    monkeypatch.setenv("TRANSCRIPTION_PROVIDERS", "whisper,google")
    with pytest.raises(SettingsError, match="whisper"):
        load_settings()


def test_providers_list_with_no_usable_provider_is_an_error(monkeypatch):
    monkeypatch.setenv("TRANSCRIPTION_PROVIDERS", "openai")
    with pytest.raises(SettingsError, match="TRANSCRIPTION_PROVIDERS"):
        load_settings()
