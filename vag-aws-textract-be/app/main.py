import asyncio
import logging
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAIError
from pinecone.exceptions import PineconeException
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.aws_services import StorageError, aws
from app.body_limit import BodySizeLimitMiddleware
from app.config import settings
from app.database import engine, get_db
from app.indexing import PipelineError, answer_with_visuals, embeddings, is_stale, now
from app.models import (
    PENDING_STATUSES,
    WORKING_STATUSES,
    Activity,
    Document,
    DocumentStatus,
    QueryLog,
    TextractRun,
    User,
)
from app.schemas import (
    AskRequest,
    AskResponse,
    DocumentOut,
    LimitsOut,
    LinkOut,
    LoginRequest,
    RegisterRequest,
    TokenOut,
    UserOut,
)
from app.security import create_token, current_user, failed_logins, hash_password, verify_password
from app.uploads import MAX_IMAGE_BYTES, UploadRejected, check_file, clean_filename
from app.vector_store import vector_store

logger = logging.getLogger(__name__)

UPSTREAM_ERRORS: tuple[type[Exception], ...] = (
    BotoCoreError,
    ClientError,
    OpenAIError,
    PineconeException,
    StorageError,
)
# Textract errors caused by the file itself rather than by AWS or our configuration.
BAD_DOCUMENT_ERRORS = {
    "BadDocumentException": "Textract không đọc được tệp này (định dạng hoặc nội dung lỗi)",
    "UnsupportedDocumentException": "Textract không hỗ trợ tệp này",
    "DocumentTooLargeException": "Tệp vượt giới hạn kích thước hoặc số trang của Textract",
}
START_ERRORS: tuple[type[Exception], ...] = (*UPSTREAM_ERRORS, RuntimeError)
DAY = timedelta(hours=24)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    yield
    await engine.dispose()


docs_enabled = not settings.is_production
app = FastAPI(
    title="LegalSight Textract VAG API",
    version="1.1.0",
    lifespan=lifespan,
    docs_url="/docs" if docs_enabled else None,
    redoc_url="/redoc" if docs_enabled else None,
    openapi_url="/openapi.json" if docs_enabled else None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)
# Multipart framing adds a little on top of the file itself.
app.add_middleware(
    BodySizeLimitMiddleware,
    max_bytes=settings.max_upload_bytes + 1024 * 1024,
    message=f"Tệp vượt quá {settings.max_upload_mb} MB",
)


def upstream_unavailable(exc: Exception, action: str) -> HTTPException:
    logger.error("%s failed: %s", action, exc, exc_info=exc)
    return HTTPException(502, "Dịch vụ lưu trữ hoặc AI tạm thời không phản hồi. Hãy thử lại sau.")


def is_locked(document: Document) -> bool:
    """A worker owns the document, or its upload request is still running."""
    if document.status in WORKING_STATUSES:
        return not is_stale(document)
    if document.status == DocumentStatus.UPLOADED:
        return document.created_at > now() - timedelta(minutes=settings.processing_stale_minutes)
    return False


def document_out(document: Document) -> DocumentOut:
    out = DocumentOut.model_validate(document)
    out.locked = is_locked(document)
    return out


async def owned_document(
    db: AsyncSession, user: User, document_id: uuid.UUID, lock: bool = False
) -> Document:
    query = select(Document).where(Document.id == document_id, Document.owner_id == user.id)
    if lock:
        query = query.with_for_update()
    document = await db.scalar(query)
    if not document:
        raise HTTPException(404, "Không tìm thấy tài liệu")
    return document


def prefix_of(document: Document) -> str:
    return document.s3_key.rsplit("/raw/", 1)[0]


@app.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
async def ready(response: Response, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    try:
        await db.execute(text("SELECT 1"))
    except (OSError, SQLAlchemyError):
        logger.exception("Database is not reachable")
        response.status_code = 503
        return {"status": "unavailable"}
    return {"status": "ready"}


@app.get("/api/v1/config", response_model=LimitsOut)
async def limits() -> LimitsOut:
    return LimitsOut(
        max_upload_mb=settings.max_upload_mb,
        max_image_mb=MAX_IMAGE_BYTES // (1024 * 1024),
        max_document_pages=settings.max_document_pages,
        allow_registration=settings.allow_registration,
    )


@app.post("/api/v1/auth/register", response_model=TokenOut, status_code=201)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenOut:
    if not settings.allow_registration:
        raise HTTPException(403, "Hệ thống đang tắt đăng ký tài khoản mới")
    email = payload.email.lower()
    if await db.scalar(select(User.id).where(User.email == email)):
        raise HTTPException(409, "Email đã tồn tại")
    user = User(
        email=email, full_name=payload.full_name, password_hash=hash_password(payload.password)
    )
    db.add(user)
    try:
        await db.flush()
        db.add(Activity(owner_id=user.id, action="user_registered", detail={}))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Email đã tồn tại") from None
    return TokenOut(access_token=create_token(user), user=UserOut.model_validate(user))


@app.post("/api/v1/auth/login", response_model=TokenOut)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenOut:
    email = payload.email.lower()
    if wait := failed_logins.retry_after(email):
        raise HTTPException(
            429,
            "Đăng nhập sai quá nhiều lần. Hãy thử lại sau ít phút.",
            headers={"Retry-After": str(wait)},
        )
    user = await db.scalar(select(User).where(User.email == email))
    if not verify_password(payload.password, user.password_hash if user else None) or not user:
        failed_logins.record_failure(email)
        raise HTTPException(401, "Email hoặc mật khẩu không đúng")
    failed_logins.reset(email)
    return TokenOut(access_token=create_token(user), user=UserOut.model_validate(user))


@app.post("/api/v1/auth/logout", status_code=204)
async def logout(user: User = Depends(current_user), db: AsyncSession = Depends(get_db)) -> None:
    # Revokes every token of this user, on every device.
    user.token_version += 1
    await db.commit()


@app.get("/api/v1/auth/me", response_model=UserOut)
async def me(user: User = Depends(current_user)) -> User:
    return user


async def lock_user(db: AsyncSession, user: User) -> None:
    """Serialise quota checks of one user, so parallel requests cannot all slip under it."""
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())


async def pages_used_today(db: AsyncSession, user: User) -> int:
    used = await db.scalar(
        select(func.coalesce(func.sum(TextractRun.pages), 0)).where(
            TextractRun.owner_id == user.id, TextractRun.created_at >= now() - DAY
        )
    )
    return int(used or 0)


async def reserve_pages(
    db: AsyncSession, user: User, document_id: uuid.UUID, pages: int
) -> TextractRun:
    """Check the pending and daily page limits and book the pages. Call under lock_user."""
    pending = await db.scalar(
        select(func.count())
        .select_from(Document)
        .where(Document.owner_id == user.id, Document.status.in_(PENDING_STATUSES))
    )
    if (pending or 0) >= settings.max_pending_documents_per_user:
        raise HTTPException(
            429, "Bạn đang có nhiều tài liệu chờ xử lý. Hãy đợi chúng xong rồi tải tiếp."
        )
    if settings.daily_page_quota:
        used = await pages_used_today(db, user)
        if used + pages > settings.daily_page_quota:
            raise HTTPException(
                429,
                f"Vượt hạn mức {settings.daily_page_quota} trang mỗi 24 giờ "
                f"(đã dùng {used} trang). Hãy thử lại sau.",
            )
    run = TextractRun(owner_id=user.id, document_id=document_id, pages=pages)
    db.add(run)
    return run


def textract_failure(exc: Exception) -> tuple[int, str]:
    code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
    if code in BAD_DOCUMENT_ERRORS:
        return 422, BAD_DOCUMENT_ERRORS[code]
    logger.error("Starting Textract failed: %s", exc, exc_info=exc)
    return 502, "Không thể khởi chạy Textract. Hãy thử xử lý lại sau."


async def start_textract(db: AsyncSession, document: Document, run: TextractRun) -> None:
    """Start a new Textract job for the document and commit. Raises HTTPException on failure."""
    try:
        job_id = await asyncio.to_thread(
            aws.start_analysis, document.s3_key, uuid.uuid4().hex, document.id.hex
        )
    except START_ERRORS as exc:
        status, message = textract_failure(exc)
        document.status = DocumentStatus.FAILED
        document.error_message = message
        await db.delete(run)  # Nothing ran, so the pages are not counted.
        await db.commit()
        raise HTTPException(status, message) from None
    document.textract_job_id = job_id
    document.status = DocumentStatus.TEXTRACT_SUBMITTED
    document.textract_started_at = now()
    document.processing_started_at = document.heartbeat_at = None
    document.attempts = 0
    document.error_message = None
    await db.commit()
    # updated_at is set by the database; load it for the response.
    await db.refresh(document)


@app.post("/api/v1/documents", response_model=DocumentOut, status_code=202)
async def upload_document(
    file: UploadFile = File(...),
    title: str = Form(..., min_length=2, max_length=255),
    matter_code: str | None = Form(default=None, max_length=120),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentOut:
    # End the transaction opened by the authentication lookup before the slow file work.
    await db.commit()
    title = title.strip()
    if len(title) < 2:
        raise HTTPException(422, "Tiêu đề cần ít nhất 2 ký tự")
    matter = (matter_code or "").strip() or None
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "upload"
        size = 0
        with path.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise HTTPException(413, f"Tệp vượt quá {settings.max_upload_mb} MB")
                target.write(chunk)
        await file.close()
        if size == 0:
            raise HTTPException(400, "Tệp rỗng")
        try:
            checked = await asyncio.to_thread(check_file, path, size, settings.max_document_pages)
        except UploadRejected as exc:
            raise HTTPException(exc.status_code, str(exc)) from None

        await lock_user(db, user)
        document_id = uuid.uuid4()
        run = await reserve_pages(db, user, document_id, checked.page_count)
        filename = clean_filename(file.filename, checked.extension)
        document = Document(
            id=document_id,
            owner_id=user.id,
            matter_code=matter,
            title=title,
            filename=filename,
            content_type=checked.content_type,
            size_bytes=size,
            page_count=checked.page_count,
            s3_key=f"{settings.s3_prefix}/users/{user.id}/documents/{document_id}/raw/source{checked.extension}",
            status=DocumentStatus.UPLOADED,
        )
        db.add(document)
        await db.commit()

        try:
            with path.open("rb") as source:
                await asyncio.to_thread(aws.put_file, source, document.s3_key, checked.content_type)
        except UPSTREAM_ERRORS as exc:
            # Nothing usable was stored: forget the document and give the pages back.
            await db.delete(document)
            await db.delete(run)
            await db.commit()
            raise upstream_unavailable(exc, "S3 upload") from None

    db.add(
        Activity(
            owner_id=user.id,
            action="document_uploaded",
            detail={"document_id": str(document_id), "filename": filename},
        )
    )
    await start_textract(db, document, run)
    return document_out(document)


@app.get("/api/v1/documents", response_model=list[DocumentOut])
async def list_documents(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> list[DocumentOut]:
    documents = await db.scalars(
        select(Document).where(Document.owner_id == user.id).order_by(Document.created_at.desc())
    )
    return [document_out(document) for document in documents]


@app.get("/api/v1/documents/{document_id}/download", response_model=LinkOut)
async def download_url(
    document_id: uuid.UUID,
    inline: bool = False,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> LinkOut:
    document = await owned_document(db, user, document_id)
    if document.status == DocumentStatus.UPLOADED:
        raise HTTPException(409, "Tệp đang được tải lên")
    try:
        url = await asyncio.to_thread(
            aws.presigned_url, document.s3_key, document.filename, document.content_type, inline
        )
    except UPSTREAM_ERRORS as exc:
        raise upstream_unavailable(exc, "Presigning download") from None
    return LinkOut(url=url)


@app.get("/api/v1/documents/{document_id}/pages/{page}", response_model=LinkOut)
async def page_image_url(
    document_id: uuid.UUID,
    page: int,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> LinkOut:
    document = await owned_document(db, user, document_id)
    if document.status != DocumentStatus.READY:
        raise HTTPException(409, "Tài liệu chưa sẵn sàng")
    if not 1 <= page <= (document.page_count or 0):
        raise HTTPException(404, "Không có trang này")
    key = f"{prefix_of(document)}/pages/{page}.jpg"
    try:
        url = await asyncio.to_thread(
            aws.presigned_url,
            key,
            f"{Path(document.filename).stem}-trang-{page}.jpg",
            "image/jpeg",
            True,
        )
    except UPSTREAM_ERRORS as exc:
        raise upstream_unavailable(exc, "Presigning page image") from None
    return LinkOut(url=url)


@app.post("/api/v1/documents/{document_id}/reprocess", response_model=DocumentOut, status_code=202)
async def reprocess_document(
    document_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> DocumentOut:
    await lock_user(db, user)
    document = await owned_document(db, user, document_id, lock=True)
    if is_locked(document) or document.status == DocumentStatus.TEXTRACT_SUBMITTED:
        raise HTTPException(409, "Tài liệu đang được xử lý")
    if document.status == DocumentStatus.UPLOADED:
        raise HTTPException(409, "Tệp gốc chưa được lưu đầy đủ; hãy xoá và tải lại")
    try:
        stored = await asyncio.to_thread(aws.exists, document.s3_key)
    except UPSTREAM_ERRORS as exc:
        raise upstream_unavailable(exc, "Checking the original file") from None
    if not stored:
        raise HTTPException(409, "Không còn tệp gốc; hãy xoá và tải lại tài liệu")
    run = await reserve_pages(db, user, document.id, document.page_count or 1)
    db.add(
        Activity(
            owner_id=user.id,
            action="document_reprocessed",
            detail={"document_id": str(document_id)},
        )
    )
    await start_textract(db, document, run)
    return document_out(document)


@app.delete("/api/v1/documents/{document_id}", status_code=204)
async def delete_document(
    document_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> None:
    document = await owned_document(db, user, document_id, lock=True)
    if is_locked(document):
        raise HTTPException(409, "Tài liệu đang được xử lý; hãy xoá sau khi xử lý xong")
    try:
        await asyncio.to_thread(vector_store.delete_document, str(user.id), str(document.id))
        await asyncio.to_thread(aws.delete_prefix, prefix_of(document))
    except UPSTREAM_ERRORS as exc:
        raise upstream_unavailable(exc, "Deleting document data") from None
    filename = document.filename
    await db.delete(document)
    db.add(
        Activity(
            owner_id=user.id,
            action="document_deleted",
            detail={"document_id": str(document_id), "filename": filename},
        )
    )
    await db.commit()


@app.post("/api/v1/query", response_model=AskResponse)
async def ask(
    payload: AskRequest, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> AskResponse:
    clauses: list[dict[str, Any]] = []
    if payload.matter_code:
        clauses.append({"matter_code": {"$eq": payload.matter_code}})
    if payload.document_ids:
        wanted = set(payload.document_ids)
        allowed = set(
            (
                await db.scalars(
                    select(Document.id).where(
                        Document.owner_id == user.id,
                        Document.status == DocumentStatus.READY,
                        Document.id.in_(wanted),
                    )
                )
            ).all()
        )
        if allowed != wanted:
            raise HTTPException(
                400, "Có tài liệu không tồn tại, chưa sẵn sàng hoặc không thuộc tài khoản"
            )
        clauses.append({"document_id": {"$in": sorted(str(item) for item in allowed)}})
    filter_ = clauses[0] if len(clauses) == 1 else {"$and": clauses} if clauses else None

    # Book the question before the paid calls, so parallel or failing requests count too.
    await lock_user(db, user)
    if settings.daily_query_quota:
        asked = await db.scalar(
            select(func.count())
            .select_from(QueryLog)
            .where(QueryLog.owner_id == user.id, QueryLog.created_at >= now() - DAY)
        )
        if (asked or 0) >= settings.daily_query_quota:
            raise HTTPException(
                429, f"Vượt hạn mức {settings.daily_query_quota} câu hỏi mỗi 24 giờ"
            )
    log = QueryLog(
        owner_id=user.id,
        question=payload.question,
        answer="",
        matter_code=payload.matter_code,
        citations=[],
    )
    db.add(log)
    # Commit also releases the connection before the slow model calls.
    await db.commit()

    try:
        vector = (await asyncio.to_thread(embeddings, [payload.question]))[0]
        # Ask for extra matches: vectors of documents that are not ready (failed,
        # being reprocessed) are dropped below.
        found = await asyncio.to_thread(
            vector_store.query, str(user.id), vector, payload.top_k * 2, filter_
        )
        found_ids = {str((match.metadata or {}).get("document_id")) for match in found}
        ready = {
            str(item)
            for item in await db.scalars(
                select(Document.id).where(
                    Document.owner_id == user.id,
                    Document.status == DocumentStatus.READY,
                    Document.id.in_([uuid.UUID(i) for i in found_ids if _is_uuid(i)]),
                )
            )
        }
        await db.commit()
        matches = [m for m in found if str((m.metadata or {}).get("document_id")) in ready]
        answer, citations = await asyncio.to_thread(
            answer_with_visuals, payload.question, matches[: payload.top_k]
        )
    except PipelineError as exc:
        await record_answer(db, log, f"[lỗi] {exc}", [])
        raise HTTPException(422, str(exc)) from None
    except UPSTREAM_ERRORS as exc:
        await record_answer(db, log, "[lỗi] dịch vụ không phản hồi", [])
        raise upstream_unavailable(exc, "Answering a question") from None
    await record_answer(db, log, answer, citations)
    db.add(Activity(owner_id=user.id, action="query_created", detail={"sources": len(citations)}))
    await db.commit()
    return AskResponse.model_validate({"answer": answer, "citations": citations})


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def record_answer(
    db: AsyncSession, log: QueryLog, answer: str, citations: list[dict[str, Any]]
) -> None:
    log.answer = answer
    log.citations = citations
    await db.commit()


@app.get("/api/v1/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: uuid.UUID, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> DocumentOut:
    return document_out(await owned_document(db, user, document_id))
