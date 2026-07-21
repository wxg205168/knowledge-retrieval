"""
RAG pipeline adapters exports.
"""

from .models import (
    DocumentMeta,
    ChunkUnit,
    SegmentUnit,
    QAPair,
    StatsResult,
)

from .id_service import IdService

# Optional exports (available after corresponding modules are added)
try:
    from .parser_service import FileParseService, ParsedTextUnit  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .chunking_service import ChunkingService  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .summarization_service import SummarizationService  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .embedding_service import EmbeddingService  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .vector_store_service import VectorStoreService, CollectionsManager  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .qa_generation_service import QAGenerationService  # type: ignore
except Exception:  # pragma: no cover
    pass

try:
    from .ingest_pipeline import IngestPipeline  # type: ignore
except Exception:  # pragma: no cover
    pass
