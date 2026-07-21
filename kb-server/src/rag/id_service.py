from __future__ import annotations

import uuid
from typing import Optional


class IdService:
    """
    Simple ID generator following the spec:
    - chunk_id = doc_id + chunk_index
    - segment_id = chunk_id + segment_index

    Concatenation uses ":" as separator to avoid ambiguity.
    """

    def __init__(self, sep: str = ":"):
        self.sep = sep

    # Document
    def new_doc_id(self, prefix: Optional[str] = None, content: Optional[bytes] = None) -> str:
        """
        Generate a document id.

        If `content` is provided, use the SHA-256 digest of the content (first 32 bytes)
        as the id (hex-encoded). Otherwise fall back to a random UUID4 hex id.
        """
        if content is not None:
            import hashlib

            digest = hashlib.sha256(content).digest()
            # SHA-256 digest is 32 bytes; take the first 32 bytes (the full digest) and hex-encode.
            id_hex = digest[:16].hex()
            return f"{prefix}{self.sep}{id_hex}" if prefix else id_hex

        base = uuid.uuid4().hex
        return f"{prefix}{self.sep}{base}" if prefix else base

    # Chunk
    def make_chunk_id(self, doc_id: str, chunk_index: int) -> str:
        return f"{doc_id}{self.sep}{chunk_index:04d}"

    # Segment
    def make_segment_id(self, chunk_id: str, segment_index: int) -> str:
        return f"{chunk_id}{self.sep}{segment_index:02d}"

    def make_qa_id(self, chunk_id: str, qa_index: int, prefix: Optional[str] = "qa") -> str:
        """
        Construct a QA id using the given chunk_id and qa_index.

        Format: {prefix}:{chunk_id}:{qa_index}
        """
        return f"{prefix}{self.sep}{chunk_id}{self.sep}{qa_index:02d}"