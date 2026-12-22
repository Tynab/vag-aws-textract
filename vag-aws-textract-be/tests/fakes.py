"""In-memory stand-ins for S3/Textract, Pinecone and OpenAI used by the tests."""

import gzip
import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any, BinaryIO

from app.aws_services import AWS, JOB_FINISHED_OK, TextractJobError


def line(block_id: str, text: str, top: float, left: float = 0.1, page: int = 1) -> dict:
    return {
        "Id": block_id,
        "BlockType": "LINE",
        "Text": text,
        "Page": page,
        "Geometry": {"BoundingBox": {"Top": top, "Left": left}},
    }


def textract_result(pages: dict[int, list[str]]) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    for page, texts in pages.items():
        for index, value in enumerate(texts):
            blocks.append(line(f"p{page}l{index}", value, top=index / 100, page=page))
    return {"DocumentMetadata": {"Pages": len(pages)}, "Blocks": blocks}


class FakeAWS:
    notification = staticmethod(AWS.notification)

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.started: list[dict[str, Any]] = []
        self.fail_start: Exception | None = None
        self.results_read: list[str] = []
        self.default_result: dict[str, Any] = textract_result({1: ["Điều 1. Phạm vi điều chỉnh"]})

    # S3
    def put_file(self, fileobj: BinaryIO, key: str, content_type: str) -> None:
        fileobj.seek(0)
        self.objects[key] = (fileobj.read(), content_type)

    def put_bytes(self, data: bytes, key: str, content_type: str) -> None:
        self.objects[key] = (data, content_type)

    def upload_path(self, path: str, key: str, content_type: str) -> None:
        with open(path, "rb") as source:
            self.objects[key] = (source.read(), content_type)

    def get_bytes(self, key: str) -> bytes:
        return self.objects[key][0]

    def exists(self, key: str) -> bool:
        return key in self.objects

    def download_to(self, key: str, path: str) -> None:
        with open(path, "wb") as target:
            target.write(self.objects[key][0])

    def presigned_url(self, key: str, filename: str, content_type: str, inline: bool) -> str:
        digest = hashlib.sha256(key.encode()).hexdigest()[:12]
        return f"https://s3.example.test/{digest}?inline={int(inline)}"

    def delete_prefix(self, prefix: str) -> None:
        prefix = prefix if prefix.endswith("/") else prefix + "/"
        for key in [key for key in self.objects if key.startswith(prefix)]:
            del self.objects[key]

    # Textract
    def start_analysis(self, key: str, token: str, job_tag: str) -> str:
        if self.fail_start:
            raise self.fail_start
        job_id = uuid.uuid4().hex
        self.started.append({"key": key, "token": token, "tag": job_tag, "job_id": job_id})
        self.jobs[job_id] = {"status": "IN_PROGRESS", "result": self.default_result}
        return job_id

    def finish(self, job_id: str, status: str = "SUCCEEDED", result: dict | None = None) -> None:
        self.jobs[job_id]["status"] = status
        if result is not None:
            self.jobs[job_id]["result"] = result

    def analysis_status(self, job_id: str) -> tuple[str, str | None]:
        job = self.jobs[job_id]
        return job["status"], job.get("message")

    def analysis_result(self, job_id: str, raw_path: str | None = None) -> dict[str, Any]:
        job = self.jobs[job_id]
        if job["status"] not in JOB_FINISHED_OK:
            raise TextractJobError(job.get("message") or job["status"])
        self.results_read.append(job_id)
        if raw_path:
            with gzip.open(raw_path, "wt", encoding="utf-8") as raw:
                raw.write(json.dumps(job["result"]) + "\n")
        return {"JobStatus": job["status"], **job["result"]}


class FakeVectorStore:
    def __init__(self) -> None:
        self.namespaces: dict[str, dict[str, dict[str, Any]]] = {}
        self.queries: list[dict[str, Any]] = []

    def upsert(self, namespace: str, vectors: list[dict[str, Any]]) -> None:
        space = self.namespaces.setdefault(namespace, {})
        for vector in vectors:
            space[vector["id"]] = vector

    def document_ids(self, namespace: str, document_id: str) -> list[str]:
        space = self.namespaces.get(namespace, {})
        return [key for key in space if key.startswith(f"{document_id}:")]

    def replace_document(
        self, namespace: str, document_id: str, vectors: list[dict[str, Any]]
    ) -> None:
        keep = {vector["id"] for vector in vectors}
        self.upsert(namespace, vectors)
        space = self.namespaces.get(namespace, {})
        for key in self.document_ids(namespace, document_id):
            if key not in keep:
                del space[key]

    def delete_document(self, namespace: str, document_id: str) -> None:
        space = self.namespaces.get(namespace, {})
        for key in [key for key in space if key.startswith(f"{document_id}:")]:
            del space[key]

    def query(self, namespace: str, vector: list[float], top_k: int, filter_: dict | None):
        self.queries.append({"namespace": namespace, "top_k": top_k, "filter": filter_})
        allowed: set[str] | None = None
        clauses = (filter_ or {}).get("$and", [filter_] if filter_ else [])
        for clause in clauses:
            if "document_id" in clause:
                allowed = set(clause["document_id"]["$in"])
        matches = [
            SimpleNamespace(id=item["id"], score=0.9, metadata=item["metadata"])
            for item in self.namespaces.get(namespace, {}).values()
            if allowed is None or item["metadata"]["document_id"] in allowed
        ]
        return matches[:top_k]


class FakeOpenAI:
    def __init__(self, dimension: int = 1536) -> None:
        self.dimension = dimension
        self.embedded: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.answer = "Theo [Nghị định, trang 1], văn bản quy định phạm vi điều chỉnh."
        self.embeddings = SimpleNamespace(create=self._embed)
        self.responses = SimpleNamespace(create=self._respond)

    def _embed(self, model: str, input: list[str], dimensions: int) -> SimpleNamespace:
        self.embedded.extend(input)
        data = [SimpleNamespace(embedding=[0.1] * dimensions) for _ in input]
        return SimpleNamespace(data=data)

    def _respond(self, model: str, input: list[dict[str, Any]]) -> SimpleNamespace:
        self.requests.append({"model": model, "input": input})
        return SimpleNamespace(output_text=self.answer, status="completed")
