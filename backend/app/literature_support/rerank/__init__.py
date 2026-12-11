"""Cross-encoder relevance scoring for retrieval.

The deployment fixes the model and endpoint; the searching user supplies the
API key. Reranking is optional: without a key the fused order is kept.
"""

from app.retrieval.ports import RerankAdapter

from .client import CohereCompatibleRerankAdapter

__all__ = ["CohereCompatibleRerankAdapter", "build_rerank_adapter"]


def build_rerank_adapter(*, api_key: str | None) -> RerankAdapter:
    """Build the deployment-wide reranker, authenticated with the caller's key."""
    from app.platform.config import settings

    return CohereCompatibleRerankAdapter(
        # Both stages share one provider, so an unset rerank URL follows embeddings.
        base_url=settings.rerank_api_url or settings.embedding_api_url,
        api_key=api_key,
        model=settings.rerank_model,
    )
