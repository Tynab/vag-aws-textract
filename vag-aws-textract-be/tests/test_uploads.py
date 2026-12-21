import secrets
from pathlib import Path

import pytest

from app.uploads import UploadRejected, check_file, clean_filename, sniff
from tests import samples


def write(tmp_path: Path, data: bytes) -> tuple[Path, int]:
    path = tmp_path / "upload"
    path.write_bytes(data)
    return path, len(data)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (samples.pdf(), "application/pdf"),
        (samples.image("PNG"), "image/png"),
        (samples.image("JPEG"), "image/jpeg"),
        (samples.image("TIFF"), "image/tiff"),
        (b"<html>", None),
    ],
)
def test_sniff_reads_the_content_not_the_name(data: bytes, expected: str | None) -> None:
    assert sniff(data[:1024]) == expected


def test_pdf_pages_are_counted(tmp_path: Path) -> None:
    checked = check_file(*write(tmp_path, samples.pdf(pages=3)), max_pages=10)
    assert (checked.content_type, checked.extension, checked.page_count) == (
        "application/pdf",
        ".pdf",
        3,
    )


def test_too_many_pages_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected) as error:
        check_file(*write(tmp_path, samples.pdf(pages=4)), max_pages=3)
    assert error.value.status_code == 413


def test_password_protected_pdf_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected, match="mật khẩu"):
        check_file(*write(tmp_path, samples.pdf(password=secrets.token_hex(8))), max_pages=10)


def test_broken_pdf_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected, match="PDF"):
        check_file(*write(tmp_path, b"%PDF-1.7\n garbage"), max_pages=10)


def test_multipage_tiff_counts_frames(tmp_path: Path) -> None:
    checked = check_file(*write(tmp_path, samples.image("TIFF", frames=3)), max_pages=10)
    assert checked.page_count == 3


def test_oversized_image_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected, match="điểm ảnh"):
        check_file(*write(tmp_path, samples.image("PNG", size=(10_001, 10))), max_pages=10)


def test_unknown_type_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected) as error:
        check_file(*write(tmp_path, b"PK\x03\x04 zip"), max_pages=10)
    assert error.value.status_code == 415


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../etc/passwd", "passwd.pdf"),
        ("evil.html", "evil.pdf"),
        ('a"b\\c.pdf', "c.pdf"),
        ("C:\\Users\\a\\Nghị định.pdf", "Nghị định.pdf"),
        ("bad\x00name\n.pdf", "badname.pdf"),
        ("", "document.pdf"),
        ("...", "document.pdf"),
    ],
)
def test_clean_filename(name: str, expected: str) -> None:
    assert clean_filename(name, ".pdf") == expected


def test_long_filename_keeps_its_extension() -> None:
    cleaned = clean_filename("a" * 400 + ".pdf", ".pdf")
    assert len(cleaned) == 200 and cleaned.endswith(".pdf")


def test_every_tiff_frame_is_size_checked(tmp_path: Path) -> None:
    from io import BytesIO

    from PIL import Image

    frames = [Image.new("1", (100, 100)), Image.new("1", (10_001, 10))]
    output = BytesIO()
    frames[0].save(output, format="TIFF", save_all=True, append_images=frames[1:])
    with pytest.raises(UploadRejected, match="điểm ảnh"):
        check_file(*write(tmp_path, output.getvalue()), max_pages=10)


def test_image_with_pdf_marker_inside_is_still_an_image() -> None:
    data = samples.image("PNG")
    assert sniff(data[:16] + b"%PDF-1.7" + data[16:1024]) == "image/png"


def test_tiff_frames_stop_counting_past_the_limit(tmp_path: Path) -> None:
    path, size = write(tmp_path, samples.image("TIFF", size=(8, 8), frames=40))
    with pytest.raises(UploadRejected) as error:
        check_file(path, size, max_pages=5)
    assert error.value.status_code == 400 or "trang" in str(error.value)
