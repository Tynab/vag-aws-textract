import json
import logging
import threading
import time
from functools import cached_property
from typing import Any

from pinecone import Pinecone, ServerlessSpec
from pinecone.exceptions import NotFoundException, PineconeApiException

from app.config import settings

logger = logging.getLogger(__name__)

# Pinecone refuses upsert requests over 2 MB; stay well under it. A 1536-dimension vector
# with its metadata is ~37 KB as JSON, so a batch holds about 40 of them.
MAX_UPSERT_BYTES = 1_500_000
MAX_UPSERT_VECTORS = 100


def upsert_batches(vectors: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    batch: list[dict[str, Any]] = []
    size = 0
    for vector in vectors:
        # Escaped JSON is the largest form the client may send, so count that.
        vector_size = len(json.dumps(vector)) + 1
        if batch and (size + vector_size > MAX_UPSERT_BYTES or len(batch) >= MAX_UPSERT_VECTORS):
            batches.append(batch)
            batch, size = [], 0
        batch.append(vector)
        size += vector_size
    if batch:
        batches.append(batch)
    return batches


class VectorStore:
    """Pinecone index with one namespace per user, so users never see each other's vectors."""

    def __init__(self) -> None:
        self._index_lock = threading.Lock()
        self._index: Any = None

    @cached_property
    def client(self) -> Pinecone:
        return Pinecone(api_key=settings.pinecone_api_key)

    def ensure_index(self) -> None:
        if settings.pinecone_index not in self.client.list_indexes().names():
            self.client.create_index(
                name=settings.pinecone_index,
                dimension=settings.embedding_dimension,
                metric="cosine",
                spec=ServerlessSpec(cloud=settings.pinecone_cloud, region=settings.pinecone_region),
            )
        deadline = time.monotonic() + 120
        while True:
            description = self.client.describe_index(settings.pinecone_index)
            if description.dimension and description.dimension != settings.embedding_dimension:
                raise RuntimeError(
                    f"Pinecone index {settings.pinecone_index} has dimension "
                    f"{description.dimension}, "
                    f"but EMBEDDING_DIMENSION={settings.embedding_dimension}"
                )
            if getattr(description.status, "ready", False):
                return
            if time.monotonic() > deadline:
                raise TimeoutError("Pinecone index was not ready after 120 seconds")
            time.sleep(2)

    @property
    def index(self) -> Any:
        # Requests run in threads: make sure only one of them looks up or creates the index.
        with self._index_lock:
            if self._index is None:
                if settings.pinecone_index_host:
                    index = self.client.Index(host=settings.pinecone_index_host)
                    dimension = getattr(index.describe_index_stats(), "dimension", None)
                    if dimension and dimension != settings.embedding_dimension:
                        raise RuntimeError(
                            f"Pinecone index has dimension {dimension}, "
                            f"but EMBEDDING_DIMENSION={settings.embedding_dimension}"
                        )
                else:
                    self.ensure_index()
                    index = self.client.Index(name=settings.pinecone_index)
                self._index = index
            return self._index

    def upsert(self, namespace: str, vectors: list[dict[str, Any]]) -> None:
        for batch in upsert_batches(vectors):
            self.index.upsert(vectors=batch, namespace=namespace)

    def document_ids(self, namespace: str, document_id: str) -> list[str]:
        """Ids of a document's vectors, or [] when the index cannot list (pod indexes)."""
        ids: list[str] = []
        try:
            for page in self.index.list(prefix=f"{document_id}:", namespace=namespace):
                ids.extend(getattr(item, "id", item) for item in (page.vectors or []))
        except NotFoundException:
            return []
        return ids

    def replace_document(
        self, namespace: str, document_id: str, vectors: list[dict[str, Any]]
    ) -> None:
        """Write a document's new vectors, then drop the old ones no longer used.

        Upserting first keeps the previous index usable if the upsert fails halfway.
        """
        try:
            old = set(self.document_ids(namespace, document_id))
        except PineconeApiException as exc:
            if getattr(exc, "status_code", None) not in {400, 405, 501}:
                raise
            # Pod indexes cannot list ids: fall back to clearing the document first.
            self.delete_document(namespace, document_id)
            old = set()
        self.upsert(namespace, vectors)
        stale = sorted(old - {vector["id"] for vector in vectors})
        for offset in range(0, len(stale), 1000):
            self.index.delete(ids=stale[offset : offset + 1000], namespace=namespace)

    def query(
        self, namespace: str, vector: list[float], top_k: int, filter_: dict | None
    ) -> list[Any]:
        result = self.index.query(
            namespace=namespace,
            vector=vector,
            top_k=top_k,
            include_metadata=True,
            include_values=False,
            filter=filter_,
        )
        return list(result.matches or [])

    def delete_document(self, namespace: str, document_id: str) -> None:
        """Delete every vector of a document.

        Vector ids start with "<document_id>:", so listing by prefix works on serverless
        indexes (which cannot delete by metadata filter). Pod-based indexes cannot list ids
        and fall back to a filtered delete.
        """
        try:
            for page in self.index.list(prefix=f"{document_id}:", namespace=namespace):
                ids = [getattr(item, "id", item) for item in (page.vectors or [])]
                if ids:
                    self.index.delete(ids=ids, namespace=namespace)
            return
        except NotFoundException:
            return  # The namespace was never created: nothing to delete.
        except PineconeApiException as exc:
            if getattr(exc, "status_code", None) not in {400, 405, 501}:
                raise
            logger.info("Index cannot list vector ids; deleting by metadata filter")
        try:
            self.index.delete(namespace=namespace, filter={"document_id": {"$eq": document_id}})
        except NotFoundException:
            return


vector_store = VectorStore()
