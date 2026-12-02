"""Ingestion, deduplication, personal corpus parsing, and file/URL importers."""

from doraku.ingest.dedup import IngestResult, canonicalize_url, compute_content_hash, ingest_document
from doraku.ingest.files import import_uploaded_file, import_url
from doraku.ingest.personal import (
    extract_filename_metadata,
    import_personal_file,
    parse_interview_blocks,
)

__all__ = [
    "IngestResult",
    "canonicalize_url",
    "compute_content_hash",
    "extract_filename_metadata",
    "import_personal_file",
    "import_uploaded_file",
    "import_url",
    "ingest_document",
    "parse_interview_blocks",
]
