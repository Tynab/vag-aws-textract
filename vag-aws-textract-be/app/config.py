from functools import cached_property, lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

SslMode = Literal["disable", "prefer", "require", "verify-ca", "verify-full"]
TEXTRACT_FEATURES = {"LAYOUT", "TABLES", "FORMS", "SIGNATURES"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # "production" turns off the interactive API docs and refuses the example secret.
    app_env: str = "development"
    app_secret_key: str = Field(min_length=32)
    log_level: str = "INFO"
    # The web app talks to the API through its own proxy, so CORS is only for other clients.
    cors_origins: str = "http://localhost:3000"
    access_token_minutes: int = Field(default=480, ge=5)
    # Anyone who can reach the site can create an account while this is on. Unset: open in
    # development, closed when APP_ENV=production.
    allow_registration: bool | None = None
    # New accounts per client IP per hour (each account gets its own daily quotas).
    registrations_per_ip_per_hour: int = Field(default=5, ge=1)
    # Failed logins in the window before more attempts are refused: per e-mail from one IP,
    # and per IP across all e-mails (password spraying).
    login_max_failed_attempts: int = Field(default=10, ge=1)
    login_max_failed_per_ip: int = Field(default=50, ge=1)
    login_lockout_seconds: int = Field(default=900, ge=1)
    # Password hashes computed at once; each takes ~70 ms of CPU and memory.
    max_concurrent_password_hashes: int = Field(default=4, ge=1)

    # Upload limits. Textract accepts PDF/TIFF up to 500 MB and 3,000 pages and
    # PNG/JPEG up to 10 MB; every page costs Textract and OpenAI money.
    max_upload_mb: int = Field(default=200, ge=1, le=500)
    max_document_pages: int = Field(default=500, ge=1, le=3000)
    # Per user, over a rolling 24 hours. 0 turns the limit off.
    daily_page_quota: int = Field(default=2000, ge=0)
    daily_query_quota: int = Field(default=300, ge=0)
    # Pages for all users together per rolling 24 hours, a ceiling on Textract spend.
    global_daily_page_quota: int = Field(default=20000, ge=0)
    max_pending_documents_per_user: int = Field(default=10, ge=1)

    postgres_user: str
    postgres_password: str
    postgres_database: str
    postgres_host: str
    postgres_port: int = 5432
    postgres_sslmode: SslMode = "disable"
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    # Server-side guards so a stuck request cannot hold locks or connections for long.
    db_statement_timeout_ms: int = Field(default=30_000, ge=0)
    db_lock_timeout_ms: int = Field(default=10_000, ge=0)
    db_idle_in_transaction_timeout_ms: int = Field(default=60_000, ge=0)

    aws_region: str
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    s3_bucket: str
    s3_prefix: str = "legal-vag"
    s3_kms_key_id: str | None = None
    s3_presigned_url_seconds: int = Field(default=300, ge=30, le=3600)
    textract_completion_mode: Literal["poll", "sqs"] = "poll"
    # FORMS is not read by the indexer and costs more than LAYOUT and TABLES together.
    textract_feature_types: str = "LAYOUT,TABLES"
    textract_sns_topic_arn: str | None = None
    textract_sns_role_arn: str | None = None
    textract_sqs_queue_url: str | None = None
    # A job still unfinished after this long is marked failed (results expire after 7 days).
    textract_job_timeout_hours: int = Field(default=24, ge=1, le=168)

    # A document in processing whose worker has not reported progress for this long is
    # treated as abandoned: a worker picks it up again and the user may delete it.
    processing_stale_minutes: int = Field(default=15, ge=2)
    worker_poll_seconds: int = Field(default=10, ge=1)
    # Documents one worker indexes at the same time.
    worker_concurrency: int = Field(default=2, ge=1, le=16)
    # Tries per Textract job, including retries after temporary provider errors.
    max_processing_attempts: int = Field(default=5, ge=1, le=20)
    # Reprocessing reuses a successful Textract job younger than this (results live 7 days).
    textract_result_reuse_days: int = Field(default=6, ge=0, le=6)
    # Longest side, in pixels, of the page images kept for answering.
    page_image_max_pixels: int = Field(default=2000, ge=500, le=4000)
    page_image_dpi: int = Field(default=144, ge=72, le=300)

    openai_api_key: str
    openai_embedding_model: str = "text-embedding-3-small"
    openai_vision_model: str = "gpt-4.1-mini"
    openai_timeout_seconds: float = Field(default=120, gt=0)
    embedding_dimension: int = Field(default=1536, ge=8)
    max_answer_images: int = Field(default=4, ge=0, le=8)

    pinecone_api_key: str
    pinecone_index: str
    # Optional: skips the control-plane lookup (and index creation) when set.
    pinecone_index_host: str | None = None
    pinecone_cloud: str = "aws"
    pinecone_region: str = "us-east-1"

    @field_validator(
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "s3_kms_key_id",
        "textract_sns_topic_arn",
        "textract_sns_role_arn",
        "textract_sqs_queue_url",
        "pinecone_index_host",
        mode="before",
    )
    @classmethod
    def empty_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        if self.textract_completion_mode == "sqs":
            required = [
                self.textract_sns_topic_arn,
                self.textract_sns_role_arn,
                self.textract_sqs_queue_url,
            ]
            if not all(required):
                raise ValueError("SNS topic, SNS role and SQS queue are required in sqs mode")
        unknown = set(self.textract_features) - TEXTRACT_FEATURES
        if not self.textract_features or unknown:
            raise ValueError(f"TEXTRACT_FEATURE_TYPES must be a subset of {TEXTRACT_FEATURES}")
        if bool(self.aws_access_key_id) != bool(self.aws_secret_access_key):
            raise ValueError("Set both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or neither")
        if self.is_production and "change-me" in self.app_secret_key:
            raise ValueError("APP_SECRET_KEY still holds the example value")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def registration_open(self) -> bool:
        if self.allow_registration is None:
            return not self.is_production
        return self.allow_registration

    @property
    def textract_features(self) -> list[str]:
        items = (item.strip().upper() for item in self.textract_feature_types.split(","))
        return sorted({item for item in items if item})

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @cached_property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    def _database_url(self, driver: str, ssl_key: str) -> URL:
        query = {} if self.postgres_sslmode == "disable" else {ssl_key: self.postgres_sslmode}
        return URL.create(
            drivername=driver,
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_database,
            query=query,
        )

    @cached_property
    def async_database_url(self) -> URL:
        # asyncpg takes the libpq-style mode names through its "ssl" argument.
        return self._database_url("postgresql+asyncpg", "ssl")

    @cached_property
    def sync_database_url(self) -> URL:
        return self._database_url("postgresql+psycopg", "sslmode")


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
