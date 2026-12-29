from dota_bot.config import Settings


def test_settings_read_windows_dotenv_and_respect_environment(tmp_path, monkeypatch):

    config = tmp_path / "config.toml"
    config.write_text('[[players]]\naccount_id = 1\nname = "Player"\n', encoding="utf-8")
    (tmp_path / ".env").write_bytes('\ufeffBOT_TOKEN="123:local-token"\r\nCHAT_ID=-123\r\n'.encode("utf-8"))
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("CHAT_ID", raising=False)
    settings = Settings.load(config)
    assert (settings.token, settings.chat_id) == ("123:local-token", -123)
    monkeypatch.setenv("BOT_TOKEN", "456:env-token")
    assert Settings.load(config).token == "456:env-token"


def test_chat_id_is_optional_and_repr_hides_credentials(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    monkeypatch.delenv("CHAT_ID", raising=False)
    monkeypatch.setenv("ADMIN_USER_ID", "123")
    for key in ("BOT_TOKEN", "STRATZ_API_TOKEN", "STEAM_API_KEY"):
        monkeypatch.setenv(key, f"secret-{key}")
    settings = Settings.load(config)
    assert settings.chat_id is None and settings.admin_user_id == 123
    assert "secret-" not in repr(settings)
