"""Storage layer: SQLite WAL/FTS5 database and immutable Markdown primitives."""

from doraku.storage.coordinator import (
    CitationValidationError,
    StorageCoordinator,
    VaultLockError,
)
from doraku.storage.db import Database
from doraku.storage.markdown import (
    BlockRecord,
    ParsedMarkdown,
    atomic_write_text,
    dump_markdown,
    index_markdown_blocks,
    new_id,
    parse_markdown_file,
    parse_markdown_text,
)

__all__ = [
    "BlockRecord",
    "CitationValidationError",
    "Database",
    "ParsedMarkdown",
    "StorageCoordinator",
    "VaultLockError",
    "atomic_write_text",
    "dump_markdown",
    "index_markdown_blocks",
    "new_id",
    "parse_markdown_file",
    "parse_markdown_text",
]
