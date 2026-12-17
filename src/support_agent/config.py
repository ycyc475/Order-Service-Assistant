"""Application runtime configuration loaded strictly from process environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings; never reads .env files or hardcodes credentials."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/support_agent"
    test_database_url: str = (
        "postgresql+psycopg://postgres:postgres@localhost:5432/support_agent_test"
    )
    enable_dev_seed: bool = False
    auth_signing_secret: str = ""
    llm_model: str = "qwen3.7-flash"
    llm_api_base: str | None = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    llm_api_key: str | None = None
    dashscope_api_key: str | None = None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
