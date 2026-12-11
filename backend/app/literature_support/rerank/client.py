"""Relevance scoring through a Cohere-compatible ``/rerank`` endpoint.

SiliconFlow, Jina and text-embeddings-inference all expose the same route shape,
so one adapter covers the remote options. It returns only an ordering per
candidate; it never writes evidence text, page numbers or citation ids.
"""

import math
from collections.abc import Sequence

import httpx
import structlog

from app.platform.config import settings
from app.platform.outbound_http import HttpClientFactory, default_http_client_factory

from ..evidence.rerank import RerankUnavailable

logger = structlog.get_logger(__name__)


class CohereCompatibleRerankAdapter:
    """One call target: the model comes from the deployment, the key from the user."""

    name = "cohere_compatible"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        http_client_factory: HttpClientFactory | None = None,
        timeout: float | None = None,
    ) -> None:
        self._base_url = (
            base_url
            if base_url is not None
            else (settings.rerank_api_url or settings.embedding_api_url)
        )
        self._api_key = api_key
        self._model = model or settings.rerank_model
        self._client_factory = http_client_factory or default_http_client_factory
        self._timeout = (
            settings.rerank_timeout_seconds if timeout is None else timeout
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url and self._api_key)

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        """Return one relevance score per document, aligned with the input order."""
        texts = list(documents)
        if not texts:
            return []
        if not self.is_configured:
            raise RerankUnavailable("rerank endpoint is not configured")

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {
            "model": self._model,
            "query": query,
            "documents": texts,
            "top_n": len(texts),
            "return_documents": False,
        }

        try:
            with self._client_factory() as client:
                response = client.post(
                    f"{self._base_url.rstrip('/')}/rerank",
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(
                        connect=client.timeout.connect,
                        read=self._timeout,
                        write=client.timeout.write,
                        pool=client.timeout.pool,
                    ),
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "provider.rerank.transport_failed", error_type=type(exc).__name__
            )
            raise RerankUnavailable("rerank transport failed") from None

        if response.status_code != 200:
            logger.warning(
                "provider.rerank.rejected", status_code=response.status_code
            )
            raise RerankUnavailable(f"rerank returned HTTP {response.status_code}")

        try:
            results = response.json()["results"]
            scores: list[float | None] = [None] * len(texts)
            for item in results:
                index = item["index"]
                if type(index) is not int or not 0 <= index < len(texts):
                    raise ValueError("invalid rerank index")
                if scores[index] is not None:
                    raise ValueError("duplicate rerank index")
                score = item["relevance_score"]
                if type(score) not in (int, float) or not math.isfinite(float(score)):
                    raise ValueError("invalid rerank score")
                scores[index] = float(score)
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning(
                "provider.rerank.invalid_response", error_type=type(exc).__name__
            )
            raise RerankUnavailable("rerank response is malformed") from None

        if any(score is None for score in scores):
            raise RerankUnavailable("rerank response left candidates unscored")
        return [float(score) for score in scores]


__all__ = ["CohereCompatibleRerankAdapter"]
