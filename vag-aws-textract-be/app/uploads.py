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
    for signature, content_type in SIGNATURES:
        if head.startswith(signature):
            return content_type
    # A PDF may start with a few junk bytes; readers accept "%PDF-" within the first 1 KB.
    if b"%PDF-" in head[:1024]:
        return "application/pdf"
    return None


def clean_filename(name: str | None, extension: str) -> str:
    """A safe display name that always ends with the extension of the real file type."""
    raw = PureWindowsPath(PurePosixPath(name or "").name).name
    raw = unicodedata.normalize("NFC", raw)
    cleaned = "".join(
        char for char in raw if unicodedata.category(char)[0] != "C" and char not in '\\"'
    ).strip(" .")
    stem = Path(cleaned).stem if Path(cleaned).suffix else cleaned
    stem = stem.strip(" .") or "document"
    # "scan.jpeg" stays as it is; "evil.html" holding a PDF becomes "evil.pdf".
    same_type = {".jpeg": ".jpg", ".tif": ".tiff"}
    suffix = Path(cleaned).suffix.lower()
    if same_type.get(suffix, suffix) == extension:
        extension = Path(cleaned).suffix
    return stem[: 200 - len(extension)] + extension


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
                # Walk the frames ourselves and stop past the limit: n_frames would read
                # every frame of a TIFF made of millions of tiny ones.
                pages = 0
                while True:
                    if max(image.size) > MAX_IMAGE_SIDE:
                        raise UploadRejected(f"Ảnh tối đa {MAX_IMAGE_SIDE} điểm ảnh mỗi cạnh")
                    pages += 1
                    if pages > max_pages:
                        raise UploadRejected(f"Tài liệu vượt giới hạn {max_pages} trang", 413)
                    try:
                        image.seek(pages)
                    except EOFError:
                        break
        except UploadRejected:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
            raise UploadRejected("Không đọc được ảnh (tệp hỏng hoặc quá lớn)") from exc

    if pages < 1:
        raise UploadRejected("Tài liệu không có trang nào")
    if pages > max_pages:
        raise UploadRejected(f"Tài liệu có {pages} trang, vượt giới hạn {max_pages} trang", 413)
    return CheckedFile(content_type=content_type, extension=extension, page_count=pages)
