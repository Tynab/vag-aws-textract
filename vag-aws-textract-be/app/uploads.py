"""Checks run on an uploaded file before it is stored or sent to Textract."""

import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import pymupdf
from PIL import Image, UnidentifiedImageError

# Textract limits for asynchronous jobs.
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # PNG and JPEG
MAX_IMAGE_SIDE = 10_000  # pixels, every side
# Stop Pillow from decoding absurd images ("decompression bombs").
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_SIDE * MAX_IMAGE_SIDE

SIGNATURES: list[tuple[bytes, str]] = [
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
]
EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
}


class UploadRejected(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class CheckedFile:
    content_type: str
    extension: str
    page_count: int


def sniff(head: bytes) -> str | None:
    # A PDF may start with a few junk bytes; readers accept "%PDF-" within the first 1 KB.
    if b"%PDF-" in head[:1024]:
        return "application/pdf"
    for signature, content_type in SIGNATURES:
        if head.startswith(signature):
            return content_type
    return None


def clean_filename(name: str | None, extension: str) -> str:
    raw = PureWindowsPath(PurePosixPath(name or "").name).name
    raw = unicodedata.normalize("NFC", raw)
    cleaned = "".join(char for char in raw if unicodedata.category(char)[0] != "C").strip(" .")
    if not cleaned:
        cleaned = f"document{extension}"
    if len(cleaned) > 200:
        stem, suffix = Path(cleaned).stem, Path(cleaned).suffix[:20]
        cleaned = stem[: 200 - len(suffix)] + suffix
    return cleaned


def check_file(path: Path, size: int, max_pages: int) -> CheckedFile:
    with path.open("rb") as handle:
        content_type = sniff(handle.read(1024))
    if content_type is None:
        raise UploadRejected("Chỉ hỗ trợ PDF, PNG, JPEG và TIFF", 415)
    extension = EXTENSIONS[content_type]

    if content_type == "application/pdf":
        try:
            with pymupdf.open(path, filetype="pdf") as pdf:
                if pdf.needs_pass or pdf.is_encrypted:
                    raise UploadRejected("PDF có mật khẩu: hãy gỡ mật khẩu rồi tải lại")
                pages = pdf.page_count
        except UploadRejected:
            raise
        except Exception as exc:
            raise UploadRejected("Không đọc được tệp PDF (tệp hỏng hoặc không hợp lệ)") from exc
    else:
        if content_type in {"image/png", "image/jpeg"} and size > MAX_IMAGE_BYTES:
            raise UploadRejected("Ảnh PNG/JPEG tối đa 10 MB (giới hạn của Textract)", 413)
        try:
            with Image.open(path) as image:
                pages = int(getattr(image, "n_frames", 1))
                if pages > max_pages:
                    raise UploadRejected(
                        f"Tài liệu có {pages} trang, vượt giới hạn {max_pages} trang", 413
                    )
                # Every frame of a TIFF has its own size.
                for frame in range(pages):
                    image.seek(frame)
                    if max(image.size) > MAX_IMAGE_SIDE:
                        raise UploadRejected(f"Ảnh tối đa {MAX_IMAGE_SIDE} điểm ảnh mỗi cạnh")
        except UploadRejected:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise UploadRejected("Không đọc được ảnh (tệp hỏng hoặc quá lớn)") from exc

    if pages < 1:
        raise UploadRejected("Tài liệu không có trang nào")
    if pages > max_pages:
        raise UploadRejected(f"Tài liệu có {pages} trang, vượt giới hạn {max_pages} trang", 413)
    return CheckedFile(content_type=content_type, extension=extension, page_count=pages)
