"""Limits and checks that keep one caller from hurting the service or other users."""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError
from httpx import AsyncClient

from app.config import settings
from app.models import DocumentStatus
from tests import samples
from tests.test_api import set_document, upload

Register = Callable[..., Awaitable[dict[str, str]]]


async def test_large_upload_without_a_session_is_refused_before_the_body(
    client: AsyncClient,
) -> None:
    body = b"x" * (2 * 1024 * 1024)
    response = await client.post(
        "/api/v1/documents",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert response.status_code == 401
    forged = await client.post(
        "/api/v1/documents",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=x", "Authorization": "Bearer x"},
    )
    assert forged.status_code == 401


async def test_json_bodies_are_small(client: AsyncClient) -> None:
    payload = json.dumps({"email": "a@example.vn", "password": "x" * (70 * 1024)})
    response = await client.post(
        "/api/v1/auth/login", content=payload, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413


async def test_validation_errors_are_vietnamese_and_never_echo_the_input(
    client: AsyncClient,
) -> None:
    secret = "ngan1"
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "khong-phai-email", "full_name": "A", "password": secret},
    )
    assert response.status_code == 422
    assert secret not in response.text and "input" not in response.text
    messages = " ".join(item["msg"] for item in response.json()["detail"])
    assert "Mật khẩu" in messages and "Email" in messages


async def test_login_limits_by_address_not_by_account(
    client: AsyncClient, register: Register, password: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.security import failed_logins_per_ip

    await register("chu@example.vn")
    attacker = {"X-Forwarded-For": "203.0.113.9"}
    wrong = {"email": "chu@example.vn", "password": password + "sai"}
    for _ in range(settings.login_max_failed_attempts):
        assert (
            await client.post("/api/v1/auth/login", json=wrong, headers=attacker)
        ).status_code == 401
    assert (
        await client.post("/api/v1/auth/login", json=wrong, headers=attacker)
    ).status_code == 429
    # The owner, from another address, still gets in.
    owner = await client.post(
        "/api/v1/auth/login",
        json={"email": "chu@example.vn", "password": password},
        headers={"X-Forwarded-For": "198.51.100.7"},
    )
    assert owner.status_code == 200

    # Guessing over many e-mails from one address is capped too.
    monkeypatch.setattr(failed_logins_per_ip, "max_attempts", 4)
    sprayer = {"X-Forwarded-For": "192.0.2.1"}
    codes = [
        (
            await client.post(
                "/api/v1/auth/login",
                json={"email": f"u{i}@example.vn", "password": password},
                headers=sprayer,
            )
        ).status_code
        for i in range(5)
    ]
    assert codes == [401, 401, 401, 401, 429]


async def test_only_the_last_forwarded_address_counts(client: AsyncClient) -> None:
    from app.security import client_ip

    class Fake:
        headers = {"x-forwarded-for": "1.2.3.4, 10.0.0.5"}
        client = None

    assert client_ip(Fake()) == "10.0.0.5"  # type: ignore[arg-type]


async def test_registration_is_closed_in_production_unless_allowed(
    client: AsyncClient, password: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"email": "moi@example.vn", "full_name": "Người mới", "password": password}
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "allow_registration", None)
    assert (await client.post("/api/v1/auth/register", json=body)).status_code == 403
    assert (await client.get("/api/v1/config")).json()["allow_registration"] is False
    monkeypatch.setattr(settings, "allow_registration", True)
    assert (await client.post("/api/v1/auth/register", json=body)).status_code == 201


async def test_registrations_per_address_are_limited(
    client: AsyncClient, password: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.security import registrations

    monkeypatch.setattr(registrations, "max_attempts", 2)
    codes = [
        (
            await client.post(
                "/api/v1/auth/register",
                json={"email": f"r{i}@example.vn", "full_name": "Ai đó", "password": password},
                headers={"X-Forwarded-For": "203.0.113.50"},
            )
        ).status_code
        for i in range(3)
    ]
    assert codes == [201, 201, 429]


async def test_global_daily_page_quota_covers_every_user(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "global_daily_page_quota", 4)
    first = await register("mot@example.vn")
    second = await register("hai@example.vn")
    assert (await upload(client, first, samples.pdf(pages=3))).status_code == 202
    refused = await upload(client, second, samples.pdf(pages=2))
    assert refused.status_code == 429 and "hệ thống" in refused.json()["detail"].lower()
    assert (await upload(client, second, samples.pdf(pages=1))).status_code == 202


async def test_failed_delete_can_be_retried(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    working = providers["aws"].delete_prefix

    def broken(prefix: str) -> None:
        raise ClientError({"Error": {"Code": "SlowDown"}}, "DeleteObjects")

    providers["aws"].delete_prefix = broken
    response = await client.delete(f"/api/v1/documents/{document_id}", headers=headers)
    assert response.status_code == 502
    listed = (await client.get("/api/v1/documents", headers=headers)).json()
    assert listed[0]["status"] == "failed" and "xoá" in listed[0]["error_message"].lower()

    providers["aws"].delete_prefix = working
    assert (
        await client.delete(f"/api/v1/documents/{document_id}", headers=headers)
    ).status_code == 204
    assert (await client.get("/api/v1/documents", headers=headers)).json() == []


async def test_a_running_delete_blocks_other_requests(
    client: AsyncClient, register: Register
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    await set_document(document_id, status=DocumentStatus.DELETING)
    assert (
        await client.delete(f"/api/v1/documents/{document_id}", headers=headers)
    ).status_code == 409
    again = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert again.status_code == 409


def test_download_links_use_sigv4(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.aws_services import AWS

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    url = AWS().presigned_url("users/a/raw/source.pdf", "Nghị định.pdf", "application/pdf", True)
    link = urlparse(url)
    query = parse_qs(link.query)
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"] and "Signature" not in query
    # The bucket's own regional host, which the web app's CSP allows for page images.
    assert link.netloc == f"{settings.s3_bucket}.s3.{settings.aws_region}.amazonaws.com"


def test_pinecone_batches_stay_under_the_request_limit() -> None:
    from app.vector_store import MAX_UPSERT_BYTES, upsert_batches

    vectors = [
        {
            "id": f"doc:{i}:0",
            "values": [0.123456789] * 1536,
            "metadata": {"text": "Điều khoản " * 300, "document_id": "doc", "page": i},
        }
        for i in range(120)
    ]
    batches = upsert_batches(vectors)
    assert sum(len(batch) for batch in batches) == 120 and len(batches) > 1
    for batch in batches:
        assert len(json.dumps(batch).encode()) <= MAX_UPSERT_BYTES < 2 * 1024 * 1024
