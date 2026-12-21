"""Background worker: waits for Textract jobs to finish and indexes the documents.

poll mode asks Textract about every submitted job; sqs mode reads the completion
notifications Textract publishes through SNS. Both modes also sweep for documents whose
worker died mid-way and for jobs that never reported back.
"""

import asyncio
import logging
import time
from datetime import timedelta

from botocore.exceptions import ClientError
from sqlalchemy import func, or_, select, update

from app.aws_services import JOB_FAILED, JOB_FINISHED_OK, aws
from app.config import settings
from app.database import SessionLocal
from app.indexing import Outcome, mark_failed, now, process_document, stale_before
from app.models import WORKING_STATUSES, Document, DocumentStatus

logger = logging.getLogger("textract-worker")

SWEEP_BATCH = 20
# In sqs mode, a submitted job is asked about directly only after this long without news.
SQS_SILENT_JOB_MINUTES = 30


async def _check_submitted(document: Document) -> None:
    job_id = document.textract_job_id or ""
    try:
        status, message = await asyncio.to_thread(aws.analysis_status, job_id)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "InvalidJobIdException":
            raise
        await mark_failed(
            document.id, "Không tìm thấy tác vụ Textract (có thể đã hết hạn).", job_id
        )
        return
    if status in JOB_FINISHED_OK:
        outcome = await process_document(document.id, job_id)
        logger.info("Document %s: %s", document.id, outcome.value)
    elif status == JOB_FAILED:
        await mark_failed(
            document.id, f"Textract không đọc được tài liệu: {message or status}", job_id
        )
    else:
        started = document.textract_started_at or document.created_at
        if started < now() - timedelta(hours=settings.textract_job_timeout_hours):
            await mark_failed(document.id, "Textract xử lý quá lâu nên tác vụ đã bị huỷ.", job_id)
            return
        # Remember when we last asked, so the next sweep looks at other jobs first.
        async with SessionLocal() as db:
            await db.execute(
                update(Document)
                .where(Document.id == document.id, Document.textract_job_id == job_id)
                .where(Document.status == DocumentStatus.TEXTRACT_SUBMITTED)
                .values(heartbeat_at=now())
            )
            await db.commit()


async def fail_interrupted_uploads() -> None:
    """An upload whose request died before Textract started stays "uploaded" forever."""
    async with SessionLocal() as db:
        await db.execute(
            update(Document)
            .where(
                Document.status == DocumentStatus.UPLOADED,
                Document.created_at < stale_before(),
            )
            .values(
                status=DocumentStatus.FAILED,
                error_message="Tải lên bị gián đoạn. Hãy xoá và tải lại tài liệu.",
            )
        )
        await db.commit()


async def sweep(submitted_older_than: timedelta | None = None) -> int:
    """Handle submitted jobs (optionally only quiet ones) and abandoned documents."""
    await fail_interrupted_uploads()
    last_checked = func.coalesce(Document.heartbeat_at, Document.textract_started_at)
    submitted = Document.status == DocumentStatus.TEXTRACT_SUBMITTED
    if submitted_older_than is not None:
        submitted = submitted & (last_checked < now() - submitted_older_than)
    abandoned = Document.status.in_(WORKING_STATUSES) & or_(
        Document.heartbeat_at.is_(None), Document.heartbeat_at < stale_before()
    )
    async with SessionLocal() as db:
        documents = list(
            (
                await db.scalars(
                    select(Document)
                    .where(or_(submitted, abandoned))
                    .order_by(last_checked.nulls_first())
                    .limit(SWEEP_BATCH)
                )
            ).all()
        )
    for document in documents:
        try:
            if document.status == DocumentStatus.TEXTRACT_SUBMITTED:
                await _check_submitted(document)
            else:
                outcome = await process_document(document.id, document.textract_job_id)
                logger.info("Recovered document %s: %s", document.id, outcome.value)
        except Exception:
            logger.exception("Cannot handle document %s", document.id)
    return len(documents)


async def run_poll_worker() -> None:
    logger.info("Polling Textract every %ss", settings.worker_poll_seconds)
    while True:
        await sweep()
        await asyncio.sleep(settings.worker_poll_seconds)


async def handle_message(body: str) -> bool:
    """Process one SQS message. Returns True when the message can be deleted."""
    try:
        event = aws.notification(body)
    except (ValueError, TypeError, AttributeError):
        logger.error("Dropping a message that is not a Textract notification: %.200s", body)
        return True
    job_id = str(event.get("JobId", ""))
    async with SessionLocal() as db:
        document = await db.scalar(select(Document).where(Document.textract_job_id == job_id))
    if document is None:
        return True  # Deleted, or the job was replaced by a newer one.
    status = event.get("Status")
    if status in JOB_FINISHED_OK:
        outcome = await process_document(document.id, job_id)
        logger.info("Document %s: %s", document.id, outcome.value)
        # BUSY: another worker holds it; let the message come back and check again.
        return outcome is not Outcome.BUSY
    if status == JOB_FAILED:
        message = event.get("StatusMessage") or status
        await mark_failed(document.id, f"Textract không đọc được tài liệu: {message}", job_id)
    return True


async def run_sqs_worker() -> None:
    queue_url = settings.textract_sqs_queue_url
    next_sweep = 0.0
    while True:
        if time.monotonic() >= next_sweep:
            await sweep(submitted_older_than=timedelta(minutes=SQS_SILENT_JOB_MINUTES))
            next_sweep = time.monotonic() + 300
        response = await asyncio.to_thread(
            aws.sqs.receive_message,
            QueueUrl=queue_url,
            MaxNumberOfMessages=5,
            WaitTimeSeconds=20,
            VisibilityTimeout=900,
        )
        for message in response.get("Messages", []):
            try:
                if await handle_message(message["Body"]):
                    await asyncio.to_thread(
                        aws.sqs.delete_message,
                        QueueUrl=queue_url,
                        ReceiptHandle=message["ReceiptHandle"],
                    )
            except Exception:
                logger.exception("SQS message processing failed; it will become visible again")


async def main() -> None:
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    if settings.textract_completion_mode == "sqs":
        await run_sqs_worker()
    else:
        await run_poll_worker()


if __name__ == "__main__":
    asyncio.run(main())
