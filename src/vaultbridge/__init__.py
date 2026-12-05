"""VaultBridge MCP — Zero-dependency local-first MCP server for Markdown & Obsidian vaults."""

from __future__ import annotations

__version__ = "0.1.0"

from .indexer import (
    DEFAULT_IGNORED_DIRS,
    DEFAULT_IGNORED_FILES,
    IndexStats,
    ParsedNote,
    PathAccessError,
    VaultIndex,
    build_fts_query,
    parse_markdown,
    safe_resolve_vault_path,
    segment_for_fts,
)

__all__ = [
    "__version__",
    "DEFAULT_IGNORED_DIRS",
    "DEFAULT_IGNORED_FILES",
    "IndexStats",
    "ParsedNote",
    "PathAccessError",
    "VaultIndex",
    "build_fts_query",
    "parse_markdown",
    "safe_resolve_vault_path",
    "segment_for_fts",
]
