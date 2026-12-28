from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # API keys come from the shared key file; the bridge .env holds bridge settings.
        # A key repeated in .env would override the shared one (later files win), so keep
        # OPENROUTER_API_KEY out of .env to avoid a stale private copy.
        env_file=(Path.home() / ".claude" / "api_keys.env", Path(__file__).parent.parent / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str
    telegram_allowed_user_id: int

    jina_api_key: str = ""
    openrouter_api_key: str = ""  # voice transcription (required for voice notes) and speech synthesis

    obsidian_vault_path: Path
    obsidian_resource_folder: str = "Resources/Saved"
    obsidian_todo_inbox: str = "todo-inbox.md"
    session_timeout_seconds: int = 90
    obsidian_reflections_folder: str = "Reflections"

    pages_repo_path: Path | None = None
    pages_base_url: str = ""


settings = Settings()
