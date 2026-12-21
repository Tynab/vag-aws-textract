import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from httpx import AsyncClient

from app import worker
from app.config import settings
from app.database import SessionLocal
from app.indexing import GENERIC_FAILURE, Outcome, now, process_document
from app.models import Document, DocumentStatus
from tests import samples
from tests.fakes import textract_result
from tests.test_api import set_document, upload

Register = Callable[..., Awaitable[dict[str, str]]]


async def get(document_id: uuid.UUID | str) -> Document:
    async with SessionLocal() as db:
        document = await db.get(Document, document_id)
        assert document is not None
        return document


async def submitted(
    client: AsyncClient, register: Register, data: bytes | None = None
) -> tuple[dict[str, str], uuid.UUID, str]:
    headers = await register()
    body = (await upload(client, headers, data)).json()
    document = await get(body["id"])
    return headers, document.id, document.textract_job_id or ""


@pytest.mark.parametrize(
    ("data", "page_count"),
    [
        (samples.pdf(pages=2), 2),
        (samples.image("PNG"), 1),
        (samples.image("JPEG"), 1),
        (samples.image("TIFF", frames=2), 2),
    ],
    ids=["pdf", "png", "jpeg", "tiff"],
)
async def test_finished_job_is_indexed_with_page_images(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    data: bytes,
    page_count: int,
) -> None:
    aws, store = providers["aws"], providers["store"]
    headers, document_id, job_id = await submitted(client, register, data)
    pages = {page: [f"Điều {page}. Nội dung"] for page in range(1, page_count + 1)}
    aws.finish(job_id, result=textract_result(pages))

    assert await worker.sweep() == 1
    document = await get(document_id)
    assert document.status == DocumentStatus.READY, document.error_message
    assert document.chunk_count == page_count and document.page_count == page_count
    vectors = store.namespaces[str(document.owner_id)]
    assert sorted(vectors) == [f"{document_id}:{page}:0" for page in pages]
    image_key = vectors[f"{document_id}:1:0"]["metadata"]["page_image_key"]
    assert image_key.endswith("/pages/1.jpg")
    image, content_type = aws.objects[image_key]
    assert content_type == "image/jpeg" and image[:3] == b"\xff\xd8\xff"
    assert any(key.endswith("/textract/result.json") for key in aws.objects)

    # The question flow now finds the document and sends its page image along.
    response = await client.post(
        "/api/v1/query",
        headers=headers,
        json={"question": "Phạm vi?", "document_ids": [str(document_id)]},
    )
    assert response.status_code == 200
    assert [c["page"] for c in response.json()["citations"]] == list(pages)
    content = providers["openai"].requests[-1]["input"][1]["content"]
    assert sum(part["type"] == "input_image" for part in content) == page_count


async def test_reprocessing_replaces_old_vectors(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    aws, store = providers["aws"], providers["store"]
    headers, document_id, job_id = await submitted(client, register, samples.pdf(pages=2))
    aws.finish(job_id, result=textract_result({1: ["một"], 2: ["hai"]}))
    await worker.sweep()
    response = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    new_job = (await get(document_id)).textract_job_id or ""
    assert response.status_code == 202 and new_job != job_id
    aws.finish(new_job, result=textract_result({1: ["chỉ còn một trang"]}))
    await worker.sweep()
    namespace = store.namespaces[str((await get(document_id)).owner_id)]
    assert sorted(namespace) == [f"{document_id}:1:0"]


async def test_running_job_is_left_alone_and_checked_in_turn(
    client: AsyncClient, register: Register
) -> None:
    _, document_id, _ = await submitted(client, register)
    await worker.sweep()
    document = await get(document_id)
    assert document.status == DocumentStatus.TEXTRACT_SUBMITTED
    assert document.heartbeat_at is not None


async def test_failed_and_expired_jobs_are_marked_failed(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    aws = providers["aws"]
    _, failed_id, failed_job = await submitted(client, register)
    aws.jobs[failed_job].update(status="FAILED", message="UNSUPPORTED_DOCUMENT")
    await worker.sweep()
    assert (await get(failed_id)).error_message == (
        "Textract không đọc được tài liệu: UNSUPPORTED_DOCUMENT"
    )

    headers = await register("late@example.vn")
    late_id = (await upload(client, headers)).json()["id"]
    long_ago = now() - timedelta(hours=settings.textract_job_timeout_hours + 1)
    await set_document(late_id, textract_started_at=long_ago)
    await worker.sweep()
    assert (await get(late_id)).status == DocumentStatus.FAILED

    headers = await register("gone@example.vn")
    gone_id = (await upload(client, headers)).json()["id"]
    gone_job = (await get(gone_id)).textract_job_id or ""
    del aws.jobs[gone_job]

    def missing(job_id: str) -> tuple[str, str | None]:
        raise ClientError({"Error": {"Code": "InvalidJobIdException"}}, "GetDocumentAnalysis")

    aws.analysis_status = missing
    await worker.sweep()
    assert "hết hạn" in ((await get(gone_id)).error_message or "")


async def test_unexpected_errors_are_logged_not_shown(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aws = providers["aws"]
    _, document_id, job_id = await submitted(client, register)
    aws.finish(job_id)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("https://internal.example/secret-endpoint exploded")

    monkeypatch.setattr(providers["store"], "upsert", broken)
    assert await process_document(document_id) is Outcome.FAILED
    document = await get(document_id)
    assert document.status == DocumentStatus.FAILED
    assert document.error_message == GENERIC_FAILURE


async def test_document_without_text_fails_with_a_clear_message(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id, result={"Blocks": []})
    assert await process_document(document_id) is Outcome.FAILED
    assert "không nhận dạng được chữ" in ((await get(document_id)).error_message or "")


async def test_partial_success_is_indexed_with_a_note(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id, status="PARTIAL_SUCCESS")
    assert await process_document(document_id) is Outcome.PROCESSED
    document = await get(document_id)
    assert document.status == DocumentStatus.READY
    assert document.error_message == "Textract chỉ đọc được một phần tài liệu."


async def test_live_claim_is_busy_and_stale_claim_is_taken_over(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    await set_document(document_id, status=DocumentStatus.INDEXING, heartbeat_at=now())
    assert await process_document(document_id, job_id) is Outcome.BUSY
    assert await worker.sweep() == 0

    stale = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    await set_document(document_id, heartbeat_at=stale)
    assert await worker.sweep() == 1
    assert (await get(document_id)).status == DocumentStatus.READY


async def test_concurrent_workers_index_a_document_once(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    outcomes = await asyncio.gather(
        process_document(document_id, job_id), process_document(document_id, job_id)
    )
    assert sorted(outcome.value for outcome in outcomes) == ["busy", "processed"]
    assert len(providers["openai"].embedded) == 1


async def test_notification_for_an_old_job_is_ignored(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    assert await process_document(document_id, "some-older-job") is Outcome.SKIPPED
    old = json.dumps({"JobId": "unknown-job", "Status": "SUCCEEDED"})
    assert await worker.handle_message(old) is True
    assert (await get(document_id)).status == DocumentStatus.TEXTRACT_SUBMITTED


async def test_sqs_messages(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    envelope = {"Message": json.dumps({"JobId": job_id, "Status": "SUCCEEDED"})}

    await set_document(document_id, status=DocumentStatus.INDEXING, heartbeat_at=now())
    # Another worker holds the document: keep the message so it comes back later.
    assert await worker.handle_message(json.dumps(envelope)) is False

    await set_document(document_id, status=DocumentStatus.TEXTRACT_SUBMITTED, heartbeat_at=None)
    assert await worker.handle_message(json.dumps(envelope)) is True
    assert (await get(document_id)).status == DocumentStatus.READY

    # Redelivered after success: nothing is indexed twice.
    embedded = len(providers["openai"].embedded)
    assert await worker.handle_message(json.dumps(envelope)) is True
    assert len(providers["openai"].embedded) == embedded


async def test_deleted_while_indexing_leaves_no_vectors(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import indexing

    headers, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    original = indexing.heartbeat

    async def delete_midway(document: Any, claim: Any, status: Any = None) -> bool:
        if status == DocumentStatus.INDEXING:
            async with SessionLocal() as db:
                row = await db.get(Document, document)
                await db.delete(row)
                await db.commit()
        return await original(document, claim, status)

    monkeypatch.setattr(indexing, "heartbeat", delete_midway)
    assert await process_document(document_id) is Outcome.SKIPPED
    assert not any(providers["store"].namespaces.values())


async def test_documents_that_keep_killing_workers_are_failed(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    from app.indexing import MAX_ATTEMPTS, TOO_MANY_ATTEMPTS

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    stale = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    await set_document(
        document_id, status=DocumentStatus.INDEXING, heartbeat_at=stale, attempts=MAX_ATTEMPTS
    )
    await worker.sweep()
    document = await get(document_id)
    assert document.status == DocumentStatus.FAILED
    assert document.error_message == TOO_MANY_ATTEMPTS


async def test_a_taken_over_worker_stops_writing(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import indexing

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    original = indexing.heartbeat

    async def taken_over(document: Any, claim: Any, status: Any = None) -> bool:
        # Another worker claims the document while this one is still running.
        await set_document(document, processing_started_at=now())
        return await original(document, claim, status)

    monkeypatch.setattr(indexing, "heartbeat", taken_over)
    assert await process_document(document_id) is Outcome.SKIPPED
    assert not any(providers["store"].namespaces.values())


async def test_interrupted_uploads_are_failed(client: AsyncClient, register: Register) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    long_ago = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    await set_document(document_id, status=DocumentStatus.UPLOADED, created_at=long_ago)
    await worker.sweep()
    assert (await get(document_id)).status == DocumentStatus.FAILED


async def test_answers_skip_documents_that_are_not_ready(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    await worker.sweep()
    await set_document(document_id, status=DocumentStatus.FAILED)
    response = await client.post("/api/v1/query", headers=headers, json={"question": "Có gì?"})
    assert response.status_code == 200
    assert response.json()["citations"] == []


async def test_malformed_sqs_message_is_dropped() -> None:
    assert await worker.handle_message("not json") is True
