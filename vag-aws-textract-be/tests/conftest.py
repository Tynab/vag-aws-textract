import os
import secrets

# Settings are read at import time, so the environment is filled in first. Values are
# generated per run: no credential-like literal lives in the repository.
DEFAULTS = {
    "APP_SECRET_KEY": secrets.token_hex(32),
    "POSTGRES_USER": os.environ.get("PGUSER", "postgres"),
    "POSTGRES_PASSWORD": os.environ.get("PGPASSWORD", ""),
    "POSTGRES_DATABASE": "unused",
    "POSTGRES_HOST": os.environ.get("PGHOST", "localhost"),
    "POSTGRES_PORT": os.environ.get("PGPORT", "5432"),
    "AWS_REGION": "ap-southeast-1",
    "S3_BUCKET": "test-bucket",
    "PINECONE_INDEX": "test-index",
    "LOGIN_MAX_FAILED_ATTEMPTS": "3",
}
for key, value in DEFAULTS.items():
    os.environ.setdefault(key, value)
# A test that forgets the fakes must never reach real services, even when the developer's
# shell holds real credentials.
os.environ.update(
    {
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
        "AWS_ACCESS_KEY_ID": "unused",
        "AWS_SECRET_ACCESS_KEY": "unused",
        "AWS_SESSION_TOKEN": "",
        "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "OPENAI_API_KEY": "unused",
        "PINECONE_API_KEY": "unused",
        "PINECONE_INDEX_HOST": "http://127.0.0.1:9",
    }
)

# Database tests drop and recreate every table, so they only run against a database
# named for them explicitly (TEXTRACT_TEST_DATABASE=...), never the one from .env.
TEST_DATABASE = os.environ.get("TEXTRACT_TEST_DATABASE")
if TEST_DATABASE:
    os.environ["POSTGRES_DATABASE"] = TEST_DATABASE

from collections.abc import AsyncIterator, Awaitable, Callable  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402

from tests.fakes import FakeAWS, FakeOpenAI, FakeVectorStore  # noqa: E402


@pytest.fixture(scope="session")
async def database() -> AsyncIterator[None]:
    if not TEST_DATABASE:
        pytest.skip("Set TEXTRACT_TEST_DATABASE to a throwaway PostgreSQL database")
    from app import models  # noqa: F401
    from app.database import Base, engine

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
    except (OSError, SQLAlchemyError) as exc:
        pytest.skip(f"PostgreSQL is not available: {exc}")
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def clean_database(database: None) -> AsyncIterator[None]:
    yield
    from app.database import engine

    async with engine.begin() as connection:
        await connection.execute(
            text("TRUNCATE activities, query_logs, documents, users RESTART IDENTITY CASCADE")
        )


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace S3/Textract, Pinecone and OpenAI with in-memory fakes."""
    from app import indexing, main, worker

    aws, store, openai = FakeAWS(), FakeVectorStore(), FakeOpenAI()
    for module in (main, indexing, worker):
        monkeypatch.setattr(module, "aws", aws, raising=False)
    for module in (main, indexing):
        monkeypatch.setattr(module, "vector_store", store)
    monkeypatch.setattr(indexing, "openai_client", openai)
    return {"aws": aws, "store": store, "openai": openai}


@pytest.fixture
async def client(clean_database: None, providers: dict[str, Any]) -> AsyncIterator[AsyncClient]:
    from app.main import app
    from app.security import failed_logins, failed_logins_per_ip, registrations

    for limiter in (failed_logins, failed_logins_per_ip, registrations):
        limiter._attempts.clear()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


@pytest.fixture(scope="session")
def password() -> str:
    return secrets.token_urlsafe(16)


@pytest.fixture
def register(client: AsyncClient, password: str) -> Callable[..., Awaitable[dict[str, str]]]:
    async def _register(email: str = "luatsu@example.vn") -> dict[str, str]:
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": email, "full_name": "Luật sư A", "password": password},
        )
        assert response.status_code == 201, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    return _register
