from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    PROJECT_NAME: str = "FIP - Financial, Inventory and Payroll System"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    POSTGRES_SERVER: str = "localhost"
    POSTGRES_USER: str = "fip_user"
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str = "fip_db"
    POSTGRES_PORT: str = "5432"
    POSTGRES_MIGRATION_USER: str | None = None
    POSTGRES_MIGRATION_PASSWORD: str | None = None

    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8

    CORS_ORIGINS: list[str] = []

    @field_validator("ENVIRONMENT")
    @classmethod
    def normalize_environment(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"development", "test", "staging", "production"}
        if value not in allowed:
            raise ValueError(f"ENVIRONMENT must be one of {sorted(allowed)}")
        return value

    def model_post_init(self, __context: object) -> None:
        if len(self.SECRET_KEY) < 32:
            raise ValueError("SECRET_KEY must contain at least 32 characters")
        if self.ENVIRONMENT == "production" and self.ACCESS_TOKEN_EXPIRE_MINUTES > 24 * 60:
            raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES cannot exceed 24 hours in production")
        migration_user_set = bool(self.POSTGRES_MIGRATION_USER)
        migration_password_set = bool(self.POSTGRES_MIGRATION_PASSWORD)
        if self.ENVIRONMENT == "production" and migration_user_set != migration_password_set:
            raise ValueError(
                "POSTGRES_MIGRATION_USER and POSTGRES_MIGRATION_PASSWORD must be configured together"
            )
        if (
            self.ENVIRONMENT == "production"
            and migration_user_set
            and self.POSTGRES_MIGRATION_USER == self.POSTGRES_USER
        ):
            raise ValueError(
                "POSTGRES_MIGRATION_USER must differ from the runtime POSTGRES_USER"
            )

    def _database_uri(self, username: str, password: str) -> str:
        return URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=self.POSTGRES_SERVER,
            port=int(self.POSTGRES_PORT),
            database=self.POSTGRES_DB,
        ).render_as_string(hide_password=False)

    @property
    def async_database_uri(self) -> str:
        """Connection used by the running API; must remain least-privileged."""
        return self._database_uri(self.POSTGRES_USER, self.POSTGRES_PASSWORD)

    @property
    def migration_async_database_uri(self) -> str:
        """Connection used by Alembic; falls back only outside production."""
        if self.POSTGRES_MIGRATION_USER and self.POSTGRES_MIGRATION_PASSWORD:
            return self._database_uri(
                self.POSTGRES_MIGRATION_USER,
                self.POSTGRES_MIGRATION_PASSWORD,
            )
        if self.ENVIRONMENT == "production":
            raise RuntimeError("Production migration database credentials are required")
        return self.async_database_uri

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)


settings = Settings()
