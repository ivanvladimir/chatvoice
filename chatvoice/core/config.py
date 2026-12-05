import os
from enum import Enum
from pathlib import Path

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.config import Config

current_file_dir = os.path.dirname(os.path.realpath(__file__))
env_path = os.path.join(current_file_dir, "..", "..", ".env")
config = Config(env_path)

APP_ROOT = Path(__file__).resolve().parent.parent


class AppSettings:
    APP_NAME: str = "Chatvoice"
    ROOT_PATH: str | None = None
    APP_DESCRIPTION: str | None = None
    APP_VERSION: str | None = None
    LICENSE_NAME: str | None = None
    CONTACT_NAME: str | None = None
    CONTACT_EMAIL: str | None = None
    FORCE_HTTPS: bool = False


_INSECURE_DEFAULT_SECRET_KEY = "secret-key"


class CryptSettings:
    SECRET_KEY: SecretStr = SecretStr(_INSECURE_DEFAULT_SECRET_KEY)
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    WS_SESSION_EXPIRE_MINUTES: int = 120
    VERIFICATION_TOKEN_EXPIRE_MINUTES: int = 60

    @model_validator(mode="after")
    def check_secret_key_is_set(self) -> "CryptSettings":
        # ENVIRONMENT lives on the EnvironmentSettings mixin; default to LOCAL
        # if this class is ever instantiated on its own (e.g. in a unit test).
        environment = getattr(self, "ENVIRONMENT", EnvironmentOption.LOCAL)
        key = self.SECRET_KEY.get_secret_value().strip()
        if environment != EnvironmentOption.LOCAL and (
            not key or key == _INSECURE_DEFAULT_SECRET_KEY
        ):
            raise ValueError(
                "SECRET_KEY must be set to a strong, unique value via .env/"
                "environment when ENVIRONMENT is not 'local' - refusing to "
                "start with the insecure default JWT signing key."
            )
        return self


class DatabaseSettings:
    pass


class SQLiteSettings(DatabaseSettings):
    SQLITE_URI: str = "./sql_app.db"
    SQLITE_SYNC_PREFIX: str = "sqlite:///"
    SQLITE_ASYNC_PREFIX: str = "sqlite+aiosqlite:///"


class AdminSettings:
    ADMIN_ENABLED: bool = True
    ADMIN_MOUNT_PATH: str = "/admin"
    # Admin login session lifetime, in minutes
    ADMIN_SESSION_TIMEOUT: int = 1440
    SESSION_SECURE_COOKIES: bool = True


class EnvironmentOption(str, Enum):
    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"


class PathSettings(BaseSettings):
    CONVERSATIONS_DIR_PATH: Path = "conversations"
    APP_ROOT_PATH: Path = APP_ROOT
    CONTENT_DIR_PATH: Path = APP_ROOT / "content"
    STATIC_DIR_PATH: Path = APP_ROOT / "static"
    TEMPLATES_FRONT_PATH: Path = APP_ROOT / "front" / "templates"
    TEMPLATES_API_PATH: Path = APP_ROOT / "api" / "templates"

    def resolved_conversation_dir(self) -> Path:
        p = Path(self.CONVERSATIONS_DIR_PATH)
        return p.resolve() if p.is_absolute() else (APP_ROOT.parent / p).resolve()


class EnvironmentSettings(BaseSettings):
    ENVIRONMENT: EnvironmentOption = EnvironmentOption.LOCAL


class CORSSettings(BaseSettings):
    CORS_ORIGINS: list[str] = ["*"]
    CORS_METHODS: list[str] = ["*"]
    CORS_HEADERS: list[str] = ["*"]


class DefaultRateLimitSettings(BaseSettings):
    DEFAULT_RATE_LIMIT_LIMIT: int = 10
    DEFAULT_RATE_LIMIT_PERIOD: int = 3600


class ClientSideCacheSettings(BaseSettings):
    CLIENT_CACHE_MAX_AGE: int = 60


class EnvironmentOption(str, Enum):
    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"


class LLMProvider(str, Enum):
    # Only providers with a client in utils/llm.py:init_llm_client belong here.
    GOOGLE = "google"
    NONE = "none"


class LLMSettings:  # <-- plain class, no BaseSettings here
    LLM_PROVIDER: LLMProvider = LLMProvider.NONE
    GOOGLE_API_KEY: SecretStr | None = None

    @model_validator(mode="after")
    def check_active_key_present(self) -> "LLMSettings":
        if self.LLM_PROVIDER == LLMProvider.GOOGLE and not (
            self.GOOGLE_API_KEY and self.GOOGLE_API_KEY.get_secret_value().strip()
        ):
            raise ValueError(
                "LLM_PROVIDER is set to 'google' but 'GOOGLE_API_KEY' is missing "
                "or empty in .env"
            )
        return self

    def get_key(self) -> str:
        assert self.GOOGLE_API_KEY is not None
        return self.GOOGLE_API_KEY.get_secret_value()


class Settings(
    AppSettings,
    CryptSettings,
    SQLiteSettings,
    PathSettings,
    AdminSettings,
    EnvironmentSettings,
    CORSSettings,
    DefaultRateLimitSettings,
    ClientSideCacheSettings,
    BaseSettings,
    LLMSettings,
):
    model_config = SettingsConfigDict(
        env_file=os.path.join(
            os.path.dirname(os.path.realpath(__file__)), "..", "..", ".env"
        ),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()


def get_settings() -> Settings:
    return settings
