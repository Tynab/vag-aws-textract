import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from httpx import AsyncClient
from sqlalchemy import select, update

from app import worker
from app.config import settings
from app.database import SessionLocal
from app.indexing import GENERIC_FAILURE, Outcome, now, process_document
from app.models import Document, DocumentStatus, TextractRun
from tests import samples
from tests.fakes import textract_result
from tests.test_api import pages_booked, set_document, upload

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
    assert any(key.endswith("/textract/result.jsonl.gz") for key in aws.objects)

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
    await set_document(document_id, textract_started_at=None)  # Force a new Textract job.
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
    from app.indexing import TOO_MANY_ATTEMPTS

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    stale = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    await set_document(
        document_id,
        status=DocumentStatus.INDEXING,
        heartbeat_at=stale,
        attempts=settings.max_processing_attempts,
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


async def test_interrupted_uploads_are_failed(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]
    long_ago = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    # The request died after storing the file, before Textract started.
    await set_document(
        document_id, status=DocumentStatus.UPLOADED, updated_at=long_ago, textract_job_id=None
    )
    await set_runs(document_id, created_at=long_ago)
    await worker.sweep()
    document = await get(document_id)
    assert document.status == DocumentStatus.FAILED
    assert document.error_message and "gián đoạn" in document.error_message
    # The pages are given back, and the half-finished upload's file is removed.
    assert await pages_booked(document_id) == 0
    assert not [key for key in providers["aws"].objects if str(document_id) in key]


async def set_runs(document_id: object, **values: Any) -> None:
    async with SessionLocal() as db:
        await db.execute(
            update(TextractRun).where(TextractRun.document_id == document_id).values(**values)
        )
        await db.commit()


async def test_interrupted_reprocess_gives_back_only_its_own_pages(
    client: AsyncClient, register: Register
) -> None:
    headers = await register()
    document_id = (await upload(client, headers)).json()["id"]  # The first job ran: 1 page.
    await set_document(document_id, status=DocumentStatus.FAILED, textract_started_at=None)
    await set_runs(document_id, created_at=now() - timedelta(minutes=40))
    # A reprocess books another page, then its request dies before Textract starts.
    from app import main

    async def dies(*args: Any) -> None:
        raise asyncio.CancelledError

    original = main.start_textract
    main.start_textract = dies  # type: ignore[assignment]
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    finally:
        main.start_textract = original
    assert await pages_booked(document_id) == 2
    long_ago = now() - timedelta(minutes=settings.processing_stale_minutes + 1)
    async with SessionLocal() as db:
        booked = (await db.execute(select(TextractRun.created_at, TextractRun.id))).all()
        newest = max(booked)[1]
        # Written in one transaction, so they carry the same time; the sweep relies on it.
        row = await db.get(Document, document_id)
        assert row is not None and row.updated_at == max(booked)[0]
        await db.execute(
            update(TextractRun).where(TextractRun.id == newest).values(created_at=long_ago)
        )
        await db.execute(
            update(Document).where(Document.id == document_id).values(updated_at=long_ago)
        )
        await db.commit()
    await worker.sweep()
    assert (await get(document_id)).status == DocumentStatus.FAILED
    assert await pages_booked(document_id) == 1  # The first, billed job still counts.


async def test_reused_result_is_indexed_in_sqs_mode(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    monkeypatch.setattr(settings, "textract_completion_mode", "sqs")
    await set_document(document_id, status=DocumentStatus.FAILED, error_message="OpenAI lỗi")
    response = await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert response.status_code == 202
    # No notification comes for an old job; the sweep takes it at once anyway.
    assert await worker.sweep(submitted_older_than=worker.SQS_SILENT_JOB) == 1
    assert (await get(document_id)).status == DocumentStatus.READY
    # Reused once: the next reprocess starts a new Textract job.
    await set_document(document_id, status=DocumentStatus.FAILED)
    await client.post(f"/api/v1/documents/{document_id}/reprocess", headers=headers)
    assert len(providers["aws"].started) == 2


async def test_silent_sqs_job_is_checked_then_left_for_a_while(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, document_id, _ = await submitted(client, register)
    monkeypatch.setattr(settings, "textract_completion_mode", "sqs")
    assert await worker.sweep(submitted_older_than=worker.SQS_SILENT_JOB) == 0  # Fresh job.
    await set_document(document_id, textract_started_at=now() - timedelta(hours=1))
    assert await worker.sweep(submitted_older_than=worker.SQS_SILENT_JOB) == 1  # Still running.
    assert await worker.sweep(submitted_older_than=worker.SQS_SILENT_JOB) == 0  # Next in 30 min.


async def test_slots_start_work_without_waiting_for_a_batch(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    slots = worker.Slots(1)
    assert await worker.sweep(slots=slots) == 1
    assert slots.free == 0
    assert await worker.sweep(slots=slots) == 0  # No free slot: nothing else starts.
    await slots.wait_for_one(timeout=10)
    assert slots.free == 1
    assert (await get(document_id)).status == DocumentStatus.READY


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


async def test_temporary_errors_are_retried_later(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2  # The HTTP client the openai package uses.
    import openai

    from app import indexing

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    working = indexing.embeddings

    def timeout(texts: list[str]) -> list[list[float]]:
        raise openai.APITimeoutError(request=httpx2.Request("POST", "https://api.openai.test"))

    monkeypatch.setattr(indexing, "embeddings", timeout)
    assert await process_document(document_id) is Outcome.RETRY
    document = await get(document_id)
    assert document.status == DocumentStatus.TEXTRACT_SUBMITTED and document.error_message is None
    assert document.attempts == 1 and document.heartbeat_at and document.heartbeat_at > now()
    assert await worker.sweep() == 0  # Waits for its back-off.

    monkeypatch.setattr(indexing, "embeddings", working)
    await set_document(document_id, heartbeat_at=now() - timedelta(seconds=1))
    assert await worker.sweep() == 1
    assert (await get(document_id)).status == DocumentStatus.READY


async def test_stopping_worker_hands_the_document_back(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from app import indexing

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    entered, release = threading.Event(), threading.Event()
    working = indexing.embeddings

    def slow(texts: list[str]) -> list[list[float]]:
        entered.set()
        release.wait(5)
        return working(texts)

    monkeypatch.setattr(indexing, "embeddings", slow)
    task = asyncio.create_task(process_document(document_id))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    # The thread cannot be stopped: the hand-back waits until it ends.
    asyncio.get_running_loop().call_later(0.2, release.set)
    with pytest.raises(asyncio.CancelledError):
        await task
    document = await get(document_id)
    # Back in the queue, at once, without using up an attempt.
    assert document.status == DocumentStatus.TEXTRACT_SUBMITTED
    assert document.attempts == 0 and document.processing_started_at is None


async def test_lost_claim_stops_the_work(
    client: AsyncClient,
    register: Register,
    providers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from app import indexing

    _, document_id, job_id = await submitted(client, register)
    providers["aws"].finish(job_id)
    monkeypatch.setattr(indexing, "HEARTBEAT_SECONDS", 0.05)
    entered, release = threading.Event(), threading.Event()
    working = indexing.embeddings

    def slow(texts: list[str]) -> list[list[float]]:
        entered.set()
        release.wait(5)
        return working(texts)

    monkeypatch.setattr(indexing, "embeddings", slow)
    task = asyncio.create_task(process_document(document_id))
    await asyncio.to_thread(entered.wait, 5)
    # A delete request takes the document while the worker waits on OpenAI.
    await set_document(document_id, status=DocumentStatus.DELETING)
    # The OpenAI call finishes after the claim was lost; nothing it returned is written.
    asyncio.get_running_loop().call_later(0.3, release.set)
    outcome = await asyncio.wait_for(task, 5)
    assert outcome is Outcome.SKIPPED
    assert not any(providers["store"].namespaces.values())
    assert (await get(document_id)).status == DocumentStatus.DELETING


async def test_sqs_error_status_fails_the_document(
    client: AsyncClient, register: Register, providers: dict[str, Any]
) -> None:
    _, document_id, job_id = await submitted(client, register)
    body = json.dumps({"JobId": job_id, "Status": "ERROR", "StatusMessage": "lỗi nội bộ"})
    assert await worker.handle_message(body) is True
    document = await get(document_id)
    assert document.status == DocumentStatus.FAILED and "lỗi nội bộ" in (
        document.error_message or ""
    )
