from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.config import settings
from app.database import SessionLocal
from app.indexing import now
from app.models import Document, DocumentStatus, TextractRun
from tests import samples

Register = Callable[..., Awaitable[dict[str, str]]]


async def upload(
    client: AsyncClient,
    headers: dict[str, str],
    data: bytes | None = None,
    name: str = "nghi-dinh.pdf",
    title: str = "Nghị định 130",
    matter_code: str | None = " HS-01 ",
) -> Any:
    form = {"title": title}
    if matter_code is not None:
        form["matter_code"] = matter_code
    return await client.post(
        "/api/v1/documents",
        headers=headers,
        data=form,
        files={"file": (name, data or samples.pdf(), "application/octet-stream")},
    )


async def set_document(document_id: object, **values: Any) -> None:
    async with SessionLocal() as db:
        await db.execute(update(Document).where(Document.id == document_id).values(**values))
        await db.commit()


async def pages_booked(document_id: object) -> int:
    async with SessionLocal() as db:
        total = await db.scalar(
            select(func.coalesce(func.sum(TextractRun.pages), 0)).where(
                TextractRun.document_id == document_id
            )
        )
        return int(total or 0)


async def test_register_login_and_logout_revokes_tokens(
    client: AsyncClient, register: Register, password: str
) -> None:
    headers = await register("A@Example.vn")
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["email"] == "a@example.vn"

    duplicate = await client.post(
        "/api/v1/auth/register",
        json={"email": "a@example.vn", "full_name": "Khác", "password": password},
    )
    assert duplicate.status_code == 409

    login = await client.post(
        "/api/v1/auth/login", json={"email": "a@EXAMPLE.vn", "password": password}
    )
    assert login.status_code == 200
    second = {"Authorization": f"Bearer {login.json()['access_token']}"}

    assert (await client.post("/api/v1/auth/logout", headers=second)).status_code == 204
    for token in (headers, second):
        assert (await client.get("/api/v1/auth/me", headers=token)).status_code == 401


async def test_failed_logins_are_limited_per_email(
    client: AsyncClient, register: Register, password: str
) -> None:
    await register("b@example.vn")
    for _ in range(settings.login_max_failed_attempts):
        wrong = await client.post(
            "/api/v1/auth/login", json={"email": "b@example.vn", "password": "x" * 9}
        )
        assert wrong.status_code == 401
    blocked = await client.post(
        "/api/v1/auth/login", json={"email": "b@example.vn", "password": password}
    )
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    unknown = await client.post(
        "/api/v1/auth/login", json={"email": "nobody@example.vn", "password": password}
    )
    assert unknown.status_code == 401


async def test_registration_can_be_turned_off(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    monkeypatch.setattr(settings, "allow_registration", False)
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "c@example.vn", "full_name": "Luật sư C", "password": password},
    )
    assert response.status_code == 403
    assert (await client.get("/api/v1/config")).json()["allow_registration"] is False


async def test_tokens_without_expiry_or_version_are_refused(client: AsyncClient) -> None:
    import jwt

    token = jwt.encode({"sub": "00000000-0000-0000-0000-000000000000"}, settings.app_secret_key)
    response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


async def test_upload_starts_textract(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    response = await upload(client, headers, samples.pdf(pages=2), name="../../Nghị định.pdf")
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "textract_submitted"
    assert body["filename"] == "Nghị định.pdf"
    assert body["matter_code"] == "HS-01"
    assert body["page_count"] == 2 and body["content_type"] == "application/pdf"
    started = providers["aws"].started[0]
    # The S3 key never contains the user's file name.
    assert started["key"].endswith(f"/documents/{body['id']}/raw/source.pdf")
    assert started["key"] in providers["aws"].objects


async def test_upload_type_comes_from_the_content(client: AsyncClient, register: Register) -> None:
    headers = await register()
    response = await upload(client, headers, b"MZ\x90\x00 not a document", name="a.pdf")
    assert response.status_code == 415
    png = await upload(client, headers, samples.image("PNG"), name="scan.pdf")
    assert png.status_code == 202 and png.json()["content_type"] == "image/png"


async def test_upload_too_large_is_refused_before_reading(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await register()
    response = await client.post(
        "/api/v1/documents",
        headers={**headers, "content-length": str(settings.max_upload_bytes * 2)},
        content=b"x",
    )
    assert response.status_code == 413


async def test_textract_rejecting_the_file_is_reported(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    from botocore.exceptions import ClientError

    headers = await register()
    providers["aws"].fail_start = ClientError(
        {"Error": {"Code": "UnsupportedDocumentException", "Message": "internal detail"}},
        "StartDocumentAnalysis",
    )
    response = await upload(client, headers)
    assert response.status_code == 422
    assert "internal detail" not in response.text
    documents = (await client.get("/api/v1/documents", headers=headers)).json()
    assert documents[0]["status"] == "failed"
    assert documents[0]["error_message"] == "Textract không hỗ trợ tệp này"


async def test_daily_page_quota_and_pending_limit(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await register()
    monkeypatch.setattr(settings, "daily_page_quota", 5)
    assert (await upload(client, headers, samples.pdf(pages=4))).status_code == 202
    over = await upload(client, headers, samples.pdf(pages=2))
    assert over.status_code == 429 and "5 trang" in over.json()["detail"]

    monkeypatch.setattr(settings, "daily_page_quota", 0)
    monkeypatch.setattr(settings, "max_pending_documents_per_user", 2)
    assert (await upload(client, headers)).status_code == 202
    assert (await upload(client, headers)).status_code == 429


async def test_documents_belong_to_their_owner(client: AsyncClient, register: Register) -> None:
    owner = await register("owner@example.vn")
    other = await register("other@example.vn")
    document_id = (await upload(client, owner)).json()["id"]
    for method, path in [
        ("GET", f"/api/v1/documents/{document_id}"),
        ("GET", f"/api/v1/documents/{document_id}/download"),
        ("POST", f"/api/v1/documents/{document_id}/reprocess"),
        ("DELETE", f"/api/v1/documents/{document_id}"),
    ]:
        response = await client.request(method, path, headers=other)
        assert response.status_code == 404, (method, path)
    assert (await client.get("/api/v1/documents", headers=other)).json() == []


async def test_delete_waits_for_a_live_worker_but_not_a_dead_one(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    await set_document(document_id, status=DocumentStatus.INDEXING, heartbeat_at=now())
    listed = (await client.get("/api/v1/documents", headers=headers)).json()
    assert listed[0]["locked"] is True
    assert (
        await client.delete(f"/api/v1/documents/{document_id}", headers=headers)
    ).status_code == 409

    stale = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    await set_document(document_id, heartbeat_at=stale)
    deleted = await client.delete(f"/api/v1/documents/{document_id}", headers=headers)
    assert deleted.status_code == 204
    assert not [key for key in providers["aws"].objects if document_id in key]


async def test_reprocess_starts_a_new_job(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    waiting = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert waiting.status_code == 409

    # The Textract job itself failed (no usable result is kept): a new job is needed.
    await set_document(
        document_id, status=DocumentStatus.FAILED, error_message="lỗi", textract_started_at=None
    )
    response = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert response.status_code == 202
    assert response.json()["status"] == "textract_submitted"
    assert response.json()["error_message"] is None
    first, second = providers["aws"].started
    assert first["job_id"] != second["job_id"] and first["token"] != second["token"]
    assert await pages_booked(document_id) == 2


async def test_reprocess_reuses_a_recent_textract_result(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    job_id = providers["aws"].started[0]["job_id"]
    await set_document(document_id, status=DocumentStatus.FAILED, error_message="OpenAI lỗi")
    response = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert response.status_code == 202
    assert response.json()["status"] == "textract_submitted"
    # No new job and no new pages: the worker reads the old job's result again.
    assert len(providers["aws"].started) == 1
    assert await pages_booked(document_id) == 1
    providers["aws"].finish(job_id)
    from app.worker import sweep

    await sweep()
    listed = (await client.get("/api/v1/documents", headers=headers)).json()
    assert listed[0]["status"] == "ready"

    # Too old: Textract no longer keeps the result, so a new job is started.
    await set_document(
        document_id,
        status=DocumentStatus.FAILED,
        textract_started_at=now() - timedelta(days=7),
    )
    again = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert again.status_code == 202 and len(providers["aws"].started) == 2


async def test_reprocess_without_the_original_gives_pages_back(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    await set_document(document_id, status=DocumentStatus.FAILED, textract_started_at=None)
    providers["aws"].objects.clear()
    response = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert response.status_code == 409
    assert await pages_booked(document_id) == 1
    listed = (await client.get("/api/v1/documents", headers=headers)).json()
    assert listed[0]["status"] == "failed" and "tệp gốc" in listed[0]["error_message"]


async def test_download_and_page_links(client: AsyncClient, register: Register) -> None:
    headers = await register()
    document_id = (await upload(client, headers, samples.pdf(pages=2))).json()["id"]
    download = await client.get(
        f"/api/v1/documents/{document_id}/download?inline=true", headers=headers
    )
    assert download.status_code == 200 and download.json()["url"].endswith("inline=1")
    not_ready = await client.get(f"/api/v1/documents/{document_id}/pages/1", headers=headers)
    assert not_ready.status_code == 409

    await set_document(document_id, status=DocumentStatus.READY)
    page = await client.get(f"/api/v1/documents/{document_id}/pages/2", headers=headers)
    assert page.status_code == 200
    missing = await client.get(f"/api/v1/documents/{document_id}/pages/3", headers=headers)
    assert missing.status_code == 404


async def test_query_checks_document_scope_and_quota(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    pending = await client.post(
        "/api/v1/query",
        headers=headers,
        json={"question": "Phạm vi điều chỉnh?", "document_ids": [document_id]},
    )
    assert pending.status_code == 400

    await set_document(document_id, status=DocumentStatus.READY)
    answer = await client.post(
        "/api/v1/query",
        headers=headers,
        json={"question": "  Phạm vi?  ", "matter_code": " HS-01 ", "document_ids": [document_id]},
    )
    assert answer.status_code == 200, answer.text
    query = providers["store"].queries[-1]
    assert query["filter"] == {
        "$and": [
            {"matter_code": {"$eq": "HS-01"}},
            {"document_id": {"$in": [document_id]}},
        ]
    }
    assert providers["openai"].embedded[-1] == "Phạm vi?"

    monkeypatch.setattr(settings, "daily_query_quota", 1)
    limited = await client.post("/api/v1/query", headers=headers, json={"question": "Lần hai?"})
    assert limited.status_code == 429


async def test_provider_errors_do_not_leak_details(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openai import OpenAIError

    headers = await register()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OpenAIError("Connection to https://api.openai.invalid refused")

    monkeypatch.setattr(providers["openai"].embeddings, "create", broken)
    response = await client.post("/api/v1/query", headers=headers, json={"question": "Có gì?"})
    assert response.status_code == 502
    assert "openai.invalid" not in response.text


async def test_health(client: AsyncClient) -> None:
    assert (await client.get("/health/live")).json() == {"status": "ok"}
    assert (await client.get("/health/ready")).json() == {"status": "ready"}


async def test_deleting_or_reprocessing_does_not_reset_the_page_quota(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await register()
    monkeypatch.setattr(settings, "daily_page_quota", 5)
    first = (await upload(client, headers, samples.pdf(pages=3))).json()["id"]
    assert (await client.delete(f"/api/v1/documents/{first}", headers=headers)).status_code == 204
    # The deleted document's Textract job already ran: its 3 pages still count.
    assert (await upload(client, headers, samples.pdf(pages=3))).status_code == 429

    second = (await upload(client, headers, samples.pdf(pages=2))).json()["id"]
    await set_document(second, status=DocumentStatus.FAILED, textract_started_at=None)
    again = await client.post(f"/api/v1/documents/{second}/reprocess", headers=headers)
    assert again.status_code == 429


async def test_failed_textract_start_or_storage_gives_pages_back(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from botocore.exceptions import ClientError

    headers = await register()
    monkeypatch.setattr(settings, "daily_page_quota", 3)
    providers["aws"].fail_start = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "StartDocumentAnalysis"
    )
    assert (await upload(client, headers, samples.pdf(pages=3))).status_code == 502
    providers["aws"].fail_start = None

    def broken_put(*args: Any) -> None:
        raise ClientError({"Error": {"Code": "SlowDown"}}, "PutObject")

    working_put = providers["aws"].put_file
    providers["aws"].put_file = broken_put
    assert (await upload(client, headers, samples.pdf(pages=3))).status_code == 502
    documents = (await client.get("/api/v1/documents", headers=headers)).json()
    # The S3 failure leaves no half-stored document behind.
    assert [doc["status"] for doc in documents] == ["failed"]
    providers["aws"].put_file = working_put
    assert (await upload(client, headers, samples.pdf(pages=3))).status_code == 202


async def test_parallel_questions_cannot_exceed_the_quota(
    client: AsyncClient, register: Register, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    headers = await register()
    monkeypatch.setattr(settings, "daily_query_quota", 2)
    responses = await asyncio.gather(
        *[
            client.post("/api/v1/query", headers=headers, json={"question": f"Câu {i}?"})
            for i in range(6)
        ]
    )
    assert sorted(r.status_code for r in responses) == [200, 200, 429, 429, 429, 429]


async def test_chunked_body_over_the_limit_gets_413(
    client: AsyncClient, register: Register
) -> None:
    from httpx import ASGITransport

    from app.body_limit import BodySizeLimitMiddleware
    from app.main import app

    headers = await register()
    limited = BodySizeLimitMiddleware(app, max_bytes=1000, message="quá lớn")

    async def body():
        for _ in range(10):
            yield b"x" * 500

    async with AsyncClient(transport=ASGITransport(app=limited), base_url="http://t") as http:
        response = await http.post(
            "/api/v1/query", headers={**headers, "content-type": "application/json"}, content=body()
        )
        small = await http.post("/api/v1/query", headers=headers, json={"question": "Nhỏ?"})
    assert response.status_code == 413 and response.json() == {"detail": "quá lớn"}
    assert small.status_code == 200
