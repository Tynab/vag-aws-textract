"""Small documents generated on the fly for the tests."""

from io import BytesIO

import pymupdf
from PIL import Image


def pdf(pages: int = 1, password: str | None = None) -> bytes:
    document = pymupdf.open()
    for number in range(pages):
        page = document.new_page()
        page.insert_text((72, 72), f"Trang {number + 1}")
    options = {}
    if password:
        options = {
            "encryption": getattr(pymupdf, "PDF_ENCRYPT_AES_256"),  # noqa: B009
            "owner_pw": password,
            "user_pw": password,
        }
    data = document.tobytes(**options)
    document.close()
    return data


def image(fmt: str = "PNG", size: tuple[int, int] = (120, 160), frames: int = 1) -> bytes:
    output = BytesIO()
    pictures = [Image.new("RGB", size, (255, 255, 255)) for _ in range(frames)]
    if frames > 1:
        pictures[0].save(output, format=fmt, save_all=True, append_images=pictures[1:])
    else:
        pictures[0].save(output, format=fmt)
    return output.getvalue()
