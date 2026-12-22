"""Run the API and the worker in one process with AWS, OpenAI and Pinecone faked.

For end-to-end browser tests only. Textract "finishes" a job a couple of seconds after it
starts, reading the real text of uploaded PDFs; presigned S3 links are served by this
process under /api/v1/_e2e/s3/ (reached through the web app's own proxy, so the
page's Content-Security-Policy allows them). The database is real (POSTGRES_* settings,
schema from alembic).

    python -m tests.e2e_server --port 8000
"""

import argparse
import asyncio
import os
import secrets
import time
from typing import Any

os.environ.setdefault("APP_SECRET_KEY", secrets.token_hex(32))
for key in ("OPENAI_API_KEY", "PINECONE_API_KEY"):
    os.environ.setdefault(key, secrets.token_hex(8))
os.environ.setdefault("PINECONE_INDEX", "e2e")
os.environ.setdefault("AWS_REGION", "ap-southeast-1")
os.environ.setdefault("S3_BUCKET", "e2e")
os.environ.setdefault("WORKER_POLL_SECONDS", "1")
# Every test registers from 127.0.0.1; keep the per-address limit out of the way.
os.environ.setdefault("REGISTRATIONS_PER_IP_PER_HOUR", "1000")
# Every provider is faked; make sure nothing can reach the real ones.
os.environ.update(
    {
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
        "AWS_ACCESS_KEY_ID": "unused",
        "AWS_SECRET_ACCESS_KEY": "unused",
        "OPENAI_BASE_URL": "http://127.0.0.1:9",
    }
)

import pymupdf  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.responses import Response  # noqa: E402

from app import indexing, main, worker  # noqa: E402
from tests.fakes import FakeAWS, FakeOpenAI, FakeVectorStore, line  # noqa: E402


class E2EAWS(FakeAWS):
    def __init__(self) -> None:
        super().__init__()
        self.links: dict[str, str] = {}

    def start_analysis(self, key: str, token: str, job_tag: str) -> str:
        job_id = super().start_analysis(key, token, job_tag)
        self.jobs[job_id].update(started=time.monotonic(), key=key)
        return job_id

    def _settle(self, job_id: str) -> None:
        job = self.jobs[job_id]
        if job["status"] != "IN_PROGRESS" or time.monotonic() - job["started"] < 2:
            return
        data, content_type = self.objects[job["key"]]
        blocks: list[dict[str, Any]] = []
        if content_type == "application/pdf":
            with pymupdf.open(stream=data, filetype="pdf") as pdf:
                pages = [page.get_text() for page in pdf]
        else:
            pages = ["Ảnh scan: nội dung trang một"]
        for number, text in enumerate(pages, start=1):
            for index, value in enumerate(item for item in text.splitlines() if item.strip()):
                blocks.append(line(f"{number}-{index}", value, top=index / 100, page=number))
        job.update(
            status="SUCCEEDED", result={"DocumentMetadata": {"Pages": len(pages)}, "Blocks": blocks}
        )

    def analysis_status(self, job_id: str) -> tuple[str, str | None]:
        self._settle(job_id)
        return super().analysis_status(job_id)

    def presigned_url(self, key: str, filename: str, content_type: str, inline: bool) -> str:
        token = secrets.token_urlsafe(12)
        self.links[token] = key
        return f"/api/v1/_e2e/s3/{token}"


class E2EOpenAI(FakeOpenAI):
    def _respond(self, model: str, input: list[dict[str, Any]]) -> Any:
        prompt = input[1]["content"][0]["text"]
        first = prompt.split("<nguon ", 1)[1]
        title = first.split('tai_lieu="', 1)[1].split('"', 1)[0]
        page = first.split('trang="', 1)[1].split('"', 1)[0]
        body = first.split(">\n", 1)[1].split("\n", 1)[0]
        self.answer = f"Theo [{title}, trang {page}]: {body}"
        return super()._respond(model, input)


aws, store, openai = E2EAWS(), FakeVectorStore(), E2EOpenAI()
for module in (main, indexing, worker):
    module.aws = aws  # type: ignore[attr-defined]
for module in (main, indexing):
    module.vector_store = store  # type: ignore[attr-defined]
indexing.openai_client = openai  # type: ignore[assignment]


@main.app.get("/api/v1/_e2e/s3/{token}", include_in_schema=False)
async def fake_s3(token: str) -> Response:
    key = aws.links.get(token)
    if key is None or key not in aws.objects:
        raise HTTPException(404)
    data, content_type = aws.objects[key]
    return Response(data, media_type=content_type)


async def serve(port: int) -> None:
    server = uvicorn.Server(uvicorn.Config(main.app, host="0.0.0.0", port=port, log_level="info"))
    worker_task = asyncio.create_task(worker.run_poll_worker())
    try:
        await server.serve()
    finally:
        worker_task.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    asyncio.run(serve(parser.parse_args().port))
