import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models import DocumentStatus


def _strip_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class RegisterRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=160)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("full_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("Họ và tên cần ít nhất 2 ký tự")
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: EmailStr
    full_name: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class LimitsOut(BaseModel):
    max_upload_mb: int
    max_image_mb: int
    max_document_pages: int
    allow_registration: bool


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    matter_code: str | None
    title: str
    filename: str
    content_type: str
    size_bytes: int
    status: DocumentStatus
    page_count: int | None
    chunk_count: int | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    # True while a worker owns the document; it cannot be deleted or reprocessed then.
    locked: bool = False


class LinkOut(BaseModel):
    url: str


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    matter_code: str | None = Field(default=None, max_length=120)
    document_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    top_k: int = Field(default=6, ge=1, le=12)

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("Câu hỏi cần ít nhất 3 ký tự")
        return value

    @field_validator("matter_code")
    @classmethod
    def strip_matter_code(cls, value: str | None) -> str | None:
        return _strip_or_none(value)


class Citation(BaseModel):
    document_id: uuid.UUID
    title: str
    page: int
    score: float


class AskResponse(BaseModel):
    answer: str
    citations: list[Citation]
