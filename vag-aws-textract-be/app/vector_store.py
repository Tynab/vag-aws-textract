import logging
import time
from functools import cached_property
from typing import Any

from pinecone import Pinecone, ServerlessSpec
from pinecone.exceptions import NotFoundException, PineconeApiException

from app.config import settings

logger = logging.getLogger(__name__)


class VectorStore:
    """Pinecone index with one namespace per user, so users never see each other's vectors."""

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

    @cached_property
    def index(self) -> Any:
        if settings.pinecone_index_host:
            return self.client.Index(host=settings.pinecone_index_host)
        self.ensure_index()
        return self.client.Index(name=settings.pinecone_index)

    def upsert(self, namespace: str, vectors: list[dict[str, Any]]) -> None:
        for offset in range(0, len(vectors), 100):
            self.index.upsert(vectors=vectors[offset : offset + 100], namespace=namespace)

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
