from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "FIP - Financial, Inventory and Payroll System"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    POSTGRES_SERVER: str = "localhost"
    POSTGRES_USER: str = "fip_user"
    POSTGRES_PASSWORD: str | None = None
    # Only the Alembic/maintenance process receives these credentials.
    POSTGRES_MIGRATION_USER: str | None = None
    POSTGRES_MIGRATION_PASSWORD: str | None = None
    POSTGRES_DB: str = "fip_db"
    POSTGRES_PORT: str = "5432"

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

    @property
    def async_database_uri(self) -> str:
        """Connection URI used by the API/runtime identity."""
        if not self.POSTGRES_PASSWORD:
            raise ValueError("POSTGRES_PASSWORD is required for the API runtime")
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    @property
    def async_migration_database_uri(self) -> str:
        """Connection URI reserved for Alembic and controlled maintenance."""
        if self.ENVIRONMENT == "production":
            if not self.POSTGRES_MIGRATION_USER:
                raise ValueError("POSTGRES_MIGRATION_USER is required for production migrations")
            if self.POSTGRES_MIGRATION_USER == self.POSTGRES_USER:
                raise ValueError("POSTGRES_MIGRATION_USER must differ from the runtime POSTGRES_USER")
            if not self.POSTGRES_MIGRATION_PASSWORD:
                raise ValueError("POSTGRES_MIGRATION_PASSWORD is required for production migrations")
        if self.POSTGRES_MIGRATION_USER:
            if not self.POSTGRES_MIGRATION_PASSWORD:
                raise ValueError("POSTGRES_MIGRATION_PASSWORD is required when POSTGRES_MIGRATION_USER is set")
            migration_user = self.POSTGRES_MIGRATION_USER
            migration_password = self.POSTGRES_MIGRATION_PASSWORD
        else:
            if self.POSTGRES_MIGRATION_PASSWORD:
                raise ValueError("POSTGRES_MIGRATION_USER is required when POSTGRES_MIGRATION_PASSWORD is set")
            if not self.POSTGRES_PASSWORD:
                raise ValueError("POSTGRES_PASSWORD is required when Alembic uses the runtime identity")
            migration_user = self.POSTGRES_USER
            migration_password = self.POSTGRES_PASSWORD
        return (
            f"postgresql+asyncpg://{migration_user}:{migration_password}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)


settings = Settings()
