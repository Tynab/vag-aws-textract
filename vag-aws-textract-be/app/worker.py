"""Background worker: waits for Textract jobs to finish and indexes the documents.

poll mode asks Textract about every submitted job; sqs mode reads the completion
notifications Textract publishes through SNS. Both modes also sweep for documents whose
worker died mid-way and for jobs that never reported back.
"""

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Awaitable
from datetime import timedelta

from botocore.exceptions import ClientError
from sqlalchemy import delete, func, or_, select, update

from app.aws_services import JOB_FAILED, JOB_FINISHED_OK, aws
from app.config import settings
from app.database import SessionLocal
from app.indexing import Outcome, mark_failed, now, process_document, stale_before
from app.models import WORKING_STATUSES, Document, DocumentStatus, TextractRun

logger = logging.getLogger("textract-worker")

SWEEP_BATCH = 20
# In sqs mode, a submitted job is asked about directly only after this long without news.
SQS_SILENT_JOB = timedelta(minutes=30)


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
        # heartbeat_at of a waiting job is when to ask next. In sqs mode the notification
        # normally comes first, so ask again only after a long silence.
        wait = SQS_SILENT_JOB if settings.textract_completion_mode == "sqs" else timedelta()
        async with SessionLocal() as db:
            await db.execute(
                update(Document)
                .where(Document.id == document.id, Document.textract_job_id == job_id)
                .where(Document.status == DocumentStatus.TEXTRACT_SUBMITTED)
                .values(heartbeat_at=now() + wait)
            )
            await db.commit()


async def fail_interrupted_uploads() -> None:
    """An upload or reprocess whose request died before Textract started.

    It would stay "uploaded" forever: mark it failed, give the reserved pages back, and
    for a fresh upload (no Textract job ever ran) remove the stored file.
    """
    async with SessionLocal() as db:
        documents = (
            await db.scalars(
                select(Document)
                .where(
                    Document.status == DocumentStatus.UPLOADED,
                    Document.updated_at < stale_before(),
                )
                .with_for_update(skip_locked=True)
            )
        ).all()
        orphans: list[str] = []
        for document in documents:
            # Only the run this request booked: it was written in the same transaction
            # that set the document to "uploaded", so both carry that transaction's time.
            await db.execute(
                delete(TextractRun).where(
                    TextractRun.document_id == document.id,
                    TextractRun.created_at == document.updated_at,
                )
            )
            document.status = DocumentStatus.FAILED
            if document.textract_job_id is None:
                document.error_message = "Tải lên bị gián đoạn. Hãy xoá và tải lại tài liệu."
                orphans.append(document.s3_key)
            else:
                document.error_message = "Xử lý lại bị gián đoạn. Hãy thử xử lý lại."
        await db.commit()
    for key in orphans:
        try:
            await asyncio.to_thread(aws.delete_prefix, key.rsplit("/raw/", 1)[0])
        except Exception:
            logger.warning("Could not remove the file of an interrupted upload", exc_info=True)


async def _handle(document: Document) -> None:
    try:
        if document.status == DocumentStatus.TEXTRACT_SUBMITTED:
            await _check_submitted(document)
        else:
            outcome = await process_document(document.id, document.textract_job_id)
            logger.info("Recovered document %s: %s", document.id, outcome.value)
    except Exception:
        logger.exception("Cannot handle document %s", document.id)


class Slots:
    """At most `size` documents in progress; a new one starts as soon as one ends.

    One long document then holds one slot only, instead of holding up a whole batch.
    """

    def __init__(self, size: int) -> None:
        self.size = size
        self.tasks: dict[asyncio.Task[None], str] = {}

    @property
    def free(self) -> int:
        return self.size - len(self.tasks)

    def busy_with(self) -> set[str]:
        return set(self.tasks.values())

    def start(self, key: str, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self.tasks[task] = key
        task.add_done_callback(self.tasks.pop)

    async def wait_for_one(self, timeout: float) -> None:
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(timeout)

    async def stop(self) -> None:
        """Cancel the work in progress; each document goes back to the queue."""
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def sweep(submitted_older_than: timedelta | None = None, slots: Slots | None = None) -> int:
    """Handle due submitted jobs and abandoned documents.

    Without `slots` it handles one batch and waits for it. With `slots` it starts only as
    many documents as there are free slots and returns at once.
    """
    await fail_interrupted_uploads()
    limit = SWEEP_BATCH if slots is None else slots.free
    if limit <= 0:
        return 0
    current = now()
    last_checked = func.coalesce(Document.heartbeat_at, Document.textract_started_at)
    # For a waiting job heartbeat_at is the earliest time to look again (a retry back-off,
    # a reprocess that reuses a finished job, or the next check of a silent job).
    submitted = (Document.status == DocumentStatus.TEXTRACT_SUBMITTED) & or_(
        Document.heartbeat_at.is_(None), Document.heartbeat_at <= current
    )
    if submitted_older_than is not None:
        # In sqs mode notifications drive progress: take a job only when it was scheduled,
        # or when no notification has come for a long time.
        submitted = submitted & or_(
            Document.heartbeat_at.is_not(None),
            Document.textract_started_at < current - submitted_older_than,
            Document.attempts > 0,
        )
    abandoned = Document.status.in_(WORKING_STATUSES) & or_(
        Document.heartbeat_at.is_(None), Document.heartbeat_at < stale_before()
    )
    query = select(Document).where(or_(submitted, abandoned))
    if slots is not None and (busy := slots.busy_with()):
        query = query.where(Document.id.not_in(busy))
    async with SessionLocal() as db:
        documents = list(
            (await db.scalars(query.order_by(last_checked.nulls_first()).limit(limit))).all()
        )
    if slots is None:
        group = asyncio.Semaphore(settings.worker_concurrency)

        async def guarded(document: Document) -> None:
            async with group:
                await _handle(document)

        await asyncio.gather(*(guarded(document) for document in documents))
    else:
        for document in documents:
            slots.start(str(document.id), _handle(document))
    return len(documents)


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def run_poll_worker() -> None:
    logger.info("Polling Textract every %ss", settings.worker_poll_seconds)
    slots = Slots(settings.worker_concurrency)
    failures = 0
    try:
        while True:
            try:
                await sweep(slots=slots)
                failures = 0
            except Exception:
                # Database or AWS unreachable: keep the worker alive and back off.
                failures += 1
                logger.exception("Sweep failed (%s in a row)", failures)
            await slots.wait_for_one(min(300, settings.worker_poll_seconds * 2 ** min(failures, 5)))
    finally:
        await slots.stop()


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
        # RETRY: the document waits for a sweep, which does not need the message.
        return outcome is not Outcome.BUSY
    if status in {JOB_FAILED, "ERROR"}:
        message = event.get("StatusMessage") or status
        await mark_failed(document.id, f"Textract không đọc được tài liệu: {message}", job_id)
    return True


SQS_VISIBILITY_SECONDS = 300


async def _process_message(queue_url: str, message: dict) -> None:
    receipt = message["ReceiptHandle"]

    async def keep_invisible() -> None:
        # Long documents take longer than the visibility timeout: extend it while working.
        while True:
            await asyncio.sleep(SQS_VISIBILITY_SECONDS / 3)
            try:
                await asyncio.to_thread(
                    aws.sqs.change_message_visibility,
                    QueueUrl=queue_url,
                    ReceiptHandle=receipt,
                    VisibilityTimeout=SQS_VISIBILITY_SECONDS,
                )
            except Exception:
                logger.warning("Could not extend an SQS message; will retry", exc_info=True)

    extender = asyncio.create_task(keep_invisible())
    try:
        if await handle_message(message["Body"]):
            await asyncio.to_thread(
                aws.sqs.delete_message, QueueUrl=queue_url, ReceiptHandle=receipt
            )
    except Exception:
        logger.exception("SQS message processing failed; it will become visible again")
    finally:
        extender.cancel()


async def run_sqs_worker() -> None:
    queue_url = settings.textract_sqs_queue_url or ""
    slots = Slots(settings.worker_concurrency)
    next_sweep = 0.0
    failures = 0
    try:
        while True:
            try:
                if time.monotonic() >= next_sweep:
                    await sweep(submitted_older_than=SQS_SILENT_JOB, slots=slots)
                    next_sweep = time.monotonic() + 60
                if slots.free <= 0:
                    await slots.wait_for_one(timeout=20)
                    continue
                response = await asyncio.to_thread(
                    aws.sqs.receive_message,
                    QueueUrl=queue_url,
                    # SQS hands out 1 to 10 messages per call.
                    MaxNumberOfMessages=min(10, slots.free),
                    WaitTimeSeconds=20,
                    VisibilityTimeout=SQS_VISIBILITY_SECONDS,
                )
                for message in response.get("Messages", []):
                    slots.start(message["MessageId"], _process_message(queue_url, message))
                failures = 0
            except Exception:
                failures += 1
                logger.exception("SQS loop failed (%s in a row)", failures)
                await _pause(min(300, 5 * 2 ** min(failures, 6)))
    finally:
        await slots.stop()


async def main() -> None:
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    runner = asyncio.create_task(
        run_sqs_worker() if settings.textract_completion_mode == "sqs" else run_poll_worker()
    )
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        # Cancelling hands documents in progress back to the queue (see process_document).
        with contextlib.suppress(NotImplementedError, AttributeError):
            loop.add_signal_handler(getattr(signal, name), runner.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await runner
    logger.info("Worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
