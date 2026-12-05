"""Local-first Markdown/Obsidian vault scanner, parser, and SQLite FTS5 incremental indexer.

100% Python standard library (Python 3.10+). Zero third-party runtime dependencies.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1"
DEFAULT_DB_RELATIVE = Path(".vaultbridge") / "index.db"
MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})

DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".obsidian",
        ".vaultbridge",
        ".trash",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "credentials",
        ".secrets",
        "secrets",
        ".ssh",
        ".gnupg",
        ".aws",
    }
)

DEFAULT_IGNORED_FILES: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.secret",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    ".ds_store",
    "thumbs.db",
)

ENTRY_NOTE_STEMS: frozenset[str] = frozenset(
    {
        "readme",
        "index",
        "start",
        "00-start-here",
        "start-here",
        "context",
        "home",
        "moc",
        "overview",
        "dashboard",
    }
)

# CJK Unified Ideographs, Extension A, Compatibility Ideographs, Kana, Hangul
_CJK_CHAR_RE = re.compile(
    r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])"
)
_CJK_RUN_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+"
)
_ALNUM_RUN_RE = re.compile(r"[A-Za-z0-9_]+")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\[\]\n]+)\]\]")
_INLINE_TAG_RE = re.compile(
    r"(?:^|[\s(\[，。；：、])#([A-Za-z0-9_\u3400-\u9fff][A-Za-z0-9_\-/\u3400-\u9fff]*)"
)
_HEX_COLOR_RE = re.compile(r"^(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_PURE_DIGITS_RE = re.compile(r"^\d+$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class PathAccessError(ValueError):
    """Raised when a requested path violates vault boundaries or ignore/security rules."""


@dataclasses.dataclass(slots=True)
class Heading:
    level: int
    text: str
    line: int
    slug: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "text": self.text,
            "line": self.line,
            "slug": self.slug,
        }


@dataclasses.dataclass(slots=True)
class WikiLink:
    raw: str
    target: str
    heading: str | None
    alias: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "target": self.target,
            "heading": self.heading,
            "alias": self.alias,
        }


@dataclasses.dataclass(slots=True)
class ParsedNote:
    path: str
    title: str
    frontmatter: dict[str, Any]
    headings: list[Heading]
    links: list[WikiLink]
    tags: list[str]
    summary: str
    body: str
    word_count: int


@dataclasses.dataclass(slots=True)
class IndexStats:
    scanned: int = 0
    indexed: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    ignored: int = 0
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _slugify(text: str) -> str:
    slug = text.strip().lower()
    slug = re.sub(r"[^\w\u3400-\u9fff\s-]", "", slug)
    slug = re.sub(r"[\s_]+", "-", slug).strip("-")
    return slug or "section"


def _strip_yaml_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].rstrip()
    return value.strip()


def _parse_yaml_scalar(raw: str) -> Any:
    val = _strip_yaml_comment(raw).strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"') and len(val) >= 2) or (
        val.startswith("'") and val.endswith("'") and len(val) >= 2
    ):
        inner = val[1:-1]
        if val.startswith('"'):
            inner = inner.replace('\\"', '"').replace("\\n", "\n")
        return inner
    lower = val.lower()
    if lower in ("null", "~", "none"):
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_s = False
        in_d = False
        for ch in inner:
            if ch == "'" and not in_d:
                in_s = not in_s
                buf.append(ch)
            elif ch == '"' and not in_s:
                in_d = not in_d
                buf.append(ch)
            elif ch == "," and not in_s and not in_d:
                token = "".join(buf).strip()
                if token:
                    items.append(_parse_yaml_scalar(token))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_yaml_scalar(tail))
        return items
    if re.fullmatch(r"-?\d+", val):
        try:
            return int(val)
        except ValueError:
            return val
    if re.fullmatch(r"-?\d+\.\d+", val):
        try:
            return float(val)
        except ValueError:
            return val
    return val


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str, int]:
    """Parse leading YAML frontmatter using pure Python stdlib.

    Returns `(frontmatter_dict, body_text, body_start_line_1based)`.
    """
    if text.startswith("\ufeff"):
        text = text[1:]

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, 1

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        stripped = lines[idx].strip()
        if stripped in ("---", "..."):
            end_idx = idx
            break

    if end_idx is None:
        return {}, text, 1

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :])
    data: dict[str, Any] = {}

    current_key: str | None = None
    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Block list item under previous key
        if stripped.startswith("- ") and current_key is not None:
            item_val = _parse_yaml_scalar(stripped[2:])
            existing = data.get(current_key)
            if isinstance(existing, list):
                existing.append(item_val)
            else:
                data[current_key] = [item_val]
            continue

        # Indented sub-key under previous key
        if raw_line[:1].isspace() and ":" in stripped and current_key is not None:
            sub_k, sub_v = stripped.split(":", 1)
            sub_k = sub_k.strip()
            existing = data.get(current_key)
            if not isinstance(existing, dict):
                existing = {}
                data[current_key] = existing
            existing[sub_k] = _parse_yaml_scalar(sub_v)
            continue

        # Top-level key: value
        if ":" in raw_line and not raw_line[:1].isspace():
            key, val_part = raw_line.split(":", 1)
            key = key.strip().strip("\"'")
            if not key:
                current_key = None
                continue
            val_clean = _strip_yaml_comment(val_part)
            if val_clean == "":
                data[key] = []
                current_key = key
            else:
                data[key] = _parse_yaml_scalar(val_part)
                current_key = key if isinstance(data[key], list) else None

    # Normalize empty placeholder lists that received no items to None
    for k, v in list(data.items()):
        if v == [] and f"{k}:" in "\n".join(fm_lines):
            # Keep [] for tags/aliases; otherwise keep [] as harmless empty list
            pass

    return data, body, end_idx + 2


def _normalize_tag(raw: str) -> str | None:
    tag = raw.strip().lstrip("#").strip()
    if not tag:
        return None
    if _HEX_COLOR_RE.fullmatch(tag) or _PURE_DIGITS_RE.fullmatch(tag):
        return None
    # Lowercase ASCII characters while preserving CJK/Unicode
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in tag)


def _extract_frontmatter_tags(frontmatter: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("tags", "tag"):
        val = frontmatter.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            parts = re.split(r"[,\s]+", val)
            for p in parts:
                norm = _normalize_tag(p)
                if norm:
                    found.append(norm)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    norm = _normalize_tag(item)
                    if norm:
                        found.append(norm)
    return found


def parse_markdown(text: str, rel_path: str) -> ParsedNote:
    """Parse Markdown/Obsidian document metadata, structure, WikiLinks, and tags."""
    frontmatter, body, body_start_line = parse_frontmatter(text)

    headings: list[Heading] = []
    links: list[WikiLink] = []
    tags_seen: dict[str, None] = {}

    for t in _extract_frontmatter_tags(frontmatter):
        tags_seen[t] = None

    in_fence = False
    fence_char = ""
    fence_len = 0
    summary_lines: list[str] = []
    collecting_summary = False

    body_lines = body.splitlines()
    for offset, line in enumerate(body_lines):
        line_no = body_start_line + offset

        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue

        if in_fence:
            continue

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            h_text = heading_match.group(2).strip()
            headings.append(
                Heading(level=level, text=h_text, line=line_no, slug=_slugify(h_text))
            )
            if collecting_summary:
                collecting_summary = False
            continue

        stripped = line.strip()
        if not summary_lines and stripped and not stripped.startswith(("---", "***", "![[")):
            collecting_summary = True
        if collecting_summary:
            if not stripped:
                collecting_summary = False
            else:
                summary_lines.append(stripped)
                if sum(len(s) for s in summary_lines) >= 220:
                    collecting_summary = False

        # Strip inline code spans before extracting links and tags
        scan_line = _INLINE_CODE_RE.sub(" ", line)

        for m in _WIKILINK_RE.finditer(scan_line):
            raw_inner = m.group(1).strip()
            if not raw_inner:
                continue
            if "|" in raw_inner:
                target_part, alias = raw_inner.split("|", 1)
                alias = alias.strip() or None
            else:
                target_part, alias = raw_inner, None

            if "#" in target_part:
                note_part, anchor_part = target_part.split("#", 1)
                heading_anchor = anchor_part.strip() or None
            else:
                note_part, heading_anchor = target_part, None

            note_part = note_part.strip()
            if not note_part:
                # Self-document heading anchor like [[#Overview]]
                continue
            links.append(
                WikiLink(
                    raw=raw_inner,
                    target=note_part,
                    heading=heading_anchor,
                    alias=alias,
                )
            )

        for tm in _INLINE_TAG_RE.finditer(scan_line):
            norm = _normalize_tag(tm.group(1))
            if norm:
                tags_seen[norm] = None

    # Resolve title: frontmatter.title > first H1 > first heading > filename stem
    title = ""
    fm_title = frontmatter.get("title")
    if isinstance(fm_title, str) and fm_title.strip():
        title = fm_title.strip()
    if not title:
        for h in headings:
            if h.level == 1:
                title = h.text
                break
    if not title and headings:
        title = headings[0].text
    if not title:
        title = Path(rel_path).stem

    summary = " ".join(summary_lines).strip()
    if len(summary) > 240:
        summary = summary[:237].rstrip() + "..."

    # Count both Latin words and CJK characters for accurate word_count
    cjk_count = len(_CJK_CHAR_RE.findall(body))
    non_cjk = _CJK_CHAR_RE.sub(" ", body)
    latin_words = len(re.findall(r"[A-Za-z0-9_]+", non_cjk))
    word_count = cjk_count + latin_words

    return ParsedNote(
        path=rel_path,
        title=title,
        frontmatter=frontmatter,
        headings=headings,
        links=links,
        tags=list(tags_seen.keys()),
        summary=summary,
        body=body,
        word_count=word_count,
    )


def segment_for_fts(text: str) -> str:
    """Prepare mixed Chinese/CJK and English text for SQLite FTS5 `unicode61`.

    Spaces out individual CJK characters while preserving Latin/numeric words intact.
    """
    if not text:
        return ""
    spaced = _CJK_CHAR_RE.sub(r" \1 ", text)
    return " ".join(spaced.split())


def build_fts_query(raw_query: str) -> str:
    """Convert a natural-language CJK/English query into a safe SQLite FTS5 MATCH expression."""
    cleaned = raw_query.strip()
    if not cleaned:
        return ""

    # Split into quoted phrases and bare tokens
    token_re = re.compile(r'"([^"]+)"|(\S+)')
    clauses: list[str] = []

    for m in token_re.finditer(cleaned):
        quoted_phrase, bare_token = m.group(1), m.group(2)
        if quoted_phrase is not None:
            seg = segment_for_fts(quoted_phrase).replace('"', " ").strip()
            if seg:
                clauses.append(f'"{seg}"')
            continue

        assert bare_token is not None
        # Extract CJK runs and Latin/digit runs from the token in order
        sub_re = re.compile(
            r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+)|([A-Za-z0-9_]+)"
        )
        for sm in sub_re.finditer(bare_token):
            cjk_run, alnum_run = sm.group(1), sm.group(2)
            if cjk_run:
                spaced = " ".join(cjk_run)
                clauses.append(f'"{spaced}"')
            elif alnum_run:
                safe_word = alnum_run.replace('"', "")
                if len(safe_word) >= 2:
                    clauses.append(f'"{safe_word}"*')
                else:
                    clauses.append(f'"{safe_word}"')

    return " ".join(clauses)


def _extract_snippet(content: str, raw_query: str, max_len: int = 220) -> str:
    """Build a clean context snippet from original unmodified note text."""
    text = re.sub(r"\s+", " ", content).strip()
    if not text:
        return ""

    # Gather search terms for locating the best window
    terms: list[str] = []
    for m in re.finditer(
        r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+|[A-Za-z0-9_]{2,}",
        raw_query,
    ):
        terms.append(m.group(0))

    lower_text = text.lower()
    best_pos = -1
    for term in sorted(terms, key=len, reverse=True):
        pos = lower_text.find(term.lower())
        if pos != -1:
            best_pos = pos
            break

    if best_pos == -1:
        snippet = text[:max_len]
        return snippet + ("..." if len(text) > max_len else "")

    start = max(0, best_pos - max_len // 3)
    end = min(len(text), start + max_len)
    if end - start < max_len and start > 0:
        start = max(0, end - max_len)

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def load_ignore_patterns(vault_root: Path) -> list[str]:
    """Load optional `.vaultbridgeignore` patterns from the vault root."""
    ignore_file = vault_root / ".vaultbridgeignore"
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    try:
        for line in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            patterns.append(stripped)
    except OSError:
        return []
    return patterns


def is_ignored_rel_path(rel_parts: tuple[str, ...], extra_patterns: list[str] | None = None) -> bool:
    """Return True if a relative path falls inside any ignored or sensitive directory/file."""
    if not rel_parts:
        return True

    # Check every directory segment and filename against sensitive/ignored rules
    for idx, part in enumerate(rel_parts):
        lower = part.lower()
        is_last = idx == len(rel_parts) - 1
        if not is_last:
            if lower in DEFAULT_IGNORED_DIRS:
                return True
        else:
            if lower in DEFAULT_IGNORED_DIRS:
                return True
            for pat in DEFAULT_IGNORED_FILES:
                if fnmatch.fnmatch(lower, pat):
                    return True

    if extra_patterns:
        posix_rel = "/".join(rel_parts)
        for pat in extra_patterns:
            clean = pat.rstrip("/")
            if not clean:
                continue
            if "/" in clean:
                if fnmatch.fnmatch(posix_rel, clean) or fnmatch.fnmatch(posix_rel, f"{clean}/*"):
                    return True
            else:
                if any(fnmatch.fnmatch(seg, clean) for seg in rel_parts):
                    return True
    return False


def safe_resolve_vault_path(
    vault_root: Path,
    rel_path: str,
    extra_patterns: list[str] | None = None,
) -> tuple[Path, str]:
    """Strictly validate and resolve a user-supplied relative path within `vault_root`.

    Blocks:
    - Empty paths, null bytes, absolute paths, Windows drive prefixes
    - `..` traversal components (including backslashes)
    - Symlinks escaping `vault_root`
    - Ignored/sensitive directories and files (`.git/`, `.obsidian/`, `Credentials/`, `.env*`, etc.)

    Returns `(resolved_absolute_path, normalized_posix_rel_path)`.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise PathAccessError("Path must be a non-empty relative path.")
    if "\x00" in rel_path:
        raise PathAccessError("Invalid path: null byte is not allowed.")

    normalized_raw = rel_path.replace("\\", "/").strip()
    if normalized_raw.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized_raw):
        raise PathAccessError("Absolute paths are not allowed; provide a vault-relative path.")

    raw_parts = [p for p in normalized_raw.split("/") if p not in ("", ".")]
    if not raw_parts:
        raise PathAccessError("Path must point to a file inside the vault.")
    if any(p == ".." for p in raw_parts):
        raise PathAccessError("Path traversal ('..') is strictly forbidden.")

    if extra_patterns is None:
        extra_patterns = load_ignore_patterns(vault_root)

    if is_ignored_rel_path(tuple(raw_parts), extra_patterns):
        raise PathAccessError("Access denied: path is in a protected or ignored location.")

    root_resolved = vault_root.resolve()
    candidate = vault_root.joinpath(*raw_parts)

    # Resolve symlinks and verify containment inside vault_root
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise PathAccessError(f"Failed to resolve path safely: {exc}") from exc

    try:
        resolved_rel = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PathAccessError("Access denied: resolved path escapes the vault root.") from exc

    if not resolved_rel.parts:
        raise PathAccessError("Path must point to a file inside the vault.")

    if is_ignored_rel_path(resolved_rel.parts, extra_patterns):
        raise PathAccessError("Access denied: target resolves to a protected or ignored location.")

    return resolved, resolved_rel.as_posix()


def _normalize_link_target(target: str) -> str:
    clean = target.replace("\\", "/").strip().strip("/")
    lower = clean.lower()
    if lower.endswith(".md"):
        lower = lower[:-3]
    elif lower.endswith(".markdown"):
        lower = lower[:-9]
    return lower


class VaultIndex:
    """SQLite FTS5 incremental index and query engine for a Markdown/Obsidian vault."""

    def __init__(self, vault_root: str | Path, db_path: str | Path | None = None) -> None:
        self.vault_root = Path(vault_root).expanduser().resolve()
        if db_path is not None:
            self.db_path = Path(db_path).expanduser().resolve()
        else:
            self.db_path = self.vault_root / DEFAULT_DB_RELATIVE
        self._ignore_patterns = load_ignore_patterns(self.vault_root)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            self._ensure_schema(conn)
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS documents (
                path TEXT PRIMARY KEY,
                stem TEXT NOT NULL,
                title TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                frontmatter_json TEXT NOT NULL,
                headings_json TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                links_json TEXT NOT NULL,
                summary TEXT NOT NULL,
                content TEXT NOT NULL,
                word_count INTEGER NOT NULL,
                indexed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_documents_stem ON documents(stem);
            CREATE INDEX IF NOT EXISTS idx_documents_mtime ON documents(mtime_ns DESC);

            CREATE TABLE IF NOT EXISTS tags (
                doc_path TEXT NOT NULL,
                tag TEXT NOT NULL,
                PRIMARY KEY (doc_path, tag),
                FOREIGN KEY (doc_path) REFERENCES documents(path) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);

            CREATE TABLE IF NOT EXISTS links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                target_raw TEXT NOT NULL,
                target_norm TEXT NOT NULL,
                target_path TEXT,
                alias TEXT,
                FOREIGN KEY (source_path) REFERENCES documents(path) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_links_source ON links(source_path);
            CREATE INDEX IF NOT EXISTS idx_links_target_path ON links(target_path);
            CREATE INDEX IF NOT EXISTS idx_links_target_norm ON links(target_norm);

            CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                path UNINDEXED,
                title,
                headings,
                tags,
                body,
                tokenize = 'unicode61 remove_diacritics 2'
            );
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    def scan_markdown_files(self) -> tuple[dict[str, Path], int]:
        """Walk the vault safely without following symlink escapes or ignored dirs.

        Returns `(mapping of posix_rel_path -> Path, ignored_count)`.
        """
        self._ignore_patterns = load_ignore_patterns(self.vault_root)
        found: dict[str, Path] = {}
        ignored_count = 0
        root_resolved = self.vault_root.resolve()

        if not root_resolved.is_dir():
            return found, ignored_count

        for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            current_dir = Path(dirpath)
            rel_dir = current_dir.relative_to(root_resolved)
            rel_dir_parts = rel_dir.parts

            # Prune ignored directories and symlink directories escaping root in-place
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                cand_parts = rel_dir_parts + (dname,)
                full_dir = current_dir / dname
                if is_ignored_rel_path(cand_parts, self._ignore_patterns):
                    ignored_count += 1
                    continue
                if full_dir.is_symlink():
                    ignored_count += 1
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                cand_parts = rel_dir_parts + (fname,)
                if is_ignored_rel_path(cand_parts, self._ignore_patterns):
                    ignored_count += 1
                    continue
                full_file = current_dir / fname
                if full_file.suffix.lower() not in MARKDOWN_EXTENSIONS:
                    continue
                # Guard against symlink files escaping vault root or pointing to ignored paths
                if full_file.is_symlink():
                    try:
                        resolved_target = full_file.resolve(strict=True)
                        target_rel = resolved_target.relative_to(root_resolved)
                        if is_ignored_rel_path(target_rel.parts, self._ignore_patterns):
                            ignored_count += 1
                            continue
                    except (OSError, ValueError):
                        ignored_count += 1
                        continue
                posix_rel = Path(*cand_parts).as_posix()
                found[posix_rel] = full_file

        return found, ignored_count

    def index(self, force: bool = False) -> IndexStats:
        """Incrementally scan and index the vault using mtime + sha256 change detection."""
        t0 = time.perf_counter()
        stats = IndexStats()
        files, ignored_count = self.scan_markdown_files()
        stats.scanned = len(files)
        stats.ignored = ignored_count

        now_iso = _utc_now_iso()
        changed = False

        with self._connect() as conn:
            existing_rows = {
                row["path"]: (row["mtime_ns"], row["size"], row["sha256"])
                for row in conn.execute("SELECT path, mtime_ns, size, sha256 FROM documents")
            }

            # Prune deleted or newly ignored documents
            deleted_paths = [p for p in existing_rows if p not in files]
            for del_path in deleted_paths:
                conn.execute("DELETE FROM documents WHERE path = ?", (del_path,))
                conn.execute("DELETE FROM documents_fts WHERE path = ?", (del_path,))
                stats.deleted += 1
                changed = True

            for rel_path, abs_path in files.items():
                try:
                    st = abs_path.stat()
                except OSError:
                    continue

                prev = existing_rows.get(rel_path)
                if not force and prev is not None:
                    prev_mtime_ns, prev_size, prev_sha256 = prev
                    # Fast path: mtime and size unchanged
                    if st.st_mtime_ns == prev_mtime_ns and st.st_size == prev_size:
                        stats.skipped += 1
                        continue

                try:
                    raw_bytes = abs_path.read_bytes()
                except OSError:
                    continue

                digest = hashlib.sha256(raw_bytes).hexdigest()
                if not force and prev is not None and digest == prev[2]:
                    # File touched without content modification: update stat metadata only
                    conn.execute(
                        "UPDATE documents SET mtime_ns = ?, size = ? WHERE path = ?",
                        (st.st_mtime_ns, st.st_size, rel_path),
                    )
                    stats.skipped += 1
                    continue

                text = raw_bytes.decode("utf-8", errors="replace")
                parsed = parse_markdown(text, rel_path)
                self._upsert_document(
                    conn=conn,
                    parsed=parsed,
                    mtime_ns=st.st_mtime_ns,
                    size=st.st_size,
                    sha256=digest,
                    indexed_at=now_iso,
                )
                if prev is None:
                    stats.indexed += 1
                else:
                    stats.updated += 1
                changed = True

            if changed or force:
                self._resolve_links(conn)

            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_indexed_at', ?)",
                (now_iso,),
            )

        stats.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return stats

    def _upsert_document(
        self,
        conn: sqlite3.Connection,
        parsed: ParsedNote,
        mtime_ns: int,
        size: int,
        sha256: str,
        indexed_at: str,
    ) -> None:
        stem = Path(parsed.path).stem.lower()
        headings_dicts = [h.to_dict() for h in parsed.headings]
        links_dicts = [lk.to_dict() for lk in parsed.links]

        conn.execute(
            """
            INSERT OR REPLACE INTO documents (
                path, stem, title, mtime_ns, size, sha256,
                frontmatter_json, headings_json, tags_json, links_json,
                summary, content, word_count, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parsed.path,
                stem,
                parsed.title,
                mtime_ns,
                size,
                sha256,
                json.dumps(parsed.frontmatter, ensure_ascii=False),
                json.dumps(headings_dicts, ensure_ascii=False),
                json.dumps(parsed.tags, ensure_ascii=False),
                json.dumps(links_dicts, ensure_ascii=False),
                parsed.summary,
                parsed.body,
                parsed.word_count,
                indexed_at,
            ),
        )

        conn.execute("DELETE FROM tags WHERE doc_path = ?", (parsed.path,))
        if parsed.tags:
            conn.executemany(
                "INSERT OR IGNORE INTO tags (doc_path, tag) VALUES (?, ?)",
                [(parsed.path, t) for t in parsed.tags],
            )

        conn.execute("DELETE FROM links WHERE source_path = ?", (parsed.path,))
        if parsed.links:
            conn.executemany(
                """
                INSERT INTO links (source_path, target_raw, target_norm, target_path, alias)
                VALUES (?, ?, ?, NULL, ?)
                """,
                [
                    (parsed.path, lk.raw, _normalize_link_target(lk.target), lk.alias)
                    for lk in parsed.links
                ],
            )

        # Refresh FTS5 entry with CJK-segmented shadow columns
        conn.execute("DELETE FROM documents_fts WHERE path = ?", (parsed.path,))
        headings_text = " ".join(h.text for h in parsed.headings)
        tags_text = " ".join(parsed.tags)
        conn.execute(
            """
            INSERT INTO documents_fts (path, title, headings, tags, body)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                parsed.path,
                segment_for_fts(parsed.title),
                segment_for_fts(headings_text),
                segment_for_fts(tags_text),
                segment_for_fts(parsed.body),
            ),
        )

    def _resolve_links(self, conn: sqlite3.Connection) -> None:
        """Resolve WikiLink targets to indexed document relative paths."""
        path_no_ext: dict[str, str] = {}
        stem_map: dict[str, list[str]] = {}
        for row in conn.execute("SELECT path, stem FROM documents"):
            p = row["path"]
            norm_no_ext = _normalize_link_target(p)
            path_no_ext[norm_no_ext] = p
            stem_map.setdefault(row["stem"], []).append(p)

        updates: list[tuple[str | None, int]] = []
        for row in conn.execute("SELECT id, target_norm FROM links"):
            tnorm = row["target_norm"]
            resolved: str | None = path_no_ext.get(tnorm)
            if resolved is None:
                stem_key = tnorm.rsplit("/", 1)[-1]
                candidates = stem_map.get(stem_key)
                if candidates:
                    # Prefer shortest path deterministically when multiple stems share a name
                    resolved = sorted(candidates, key=lambda x: (x.count("/"), x))[0]
            updates.append((resolved, row["id"]))

        if updates:
            conn.executemany("UPDATE links SET target_path = ? WHERE id = ?", updates)

    def ensure_indexed(self) -> None:
        """Create the index if the SQLite DB does not exist yet."""
        if not self.db_path.exists():
            self.index()

    def search(
        self,
        query: str,
        limit: int = 10,
        tag: str | None = None,
        path_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run weighted BM25 full-text search across English and Chinese notes."""
        self.ensure_indexed()
        limit = max(1, min(int(limit), 50))
        fts_query = build_fts_query(query)
        if not fts_query:
            return []

        where_clauses = ["documents_fts MATCH ?"]
        params: list[Any] = [fts_query]

        if tag:
            norm_tag = _normalize_tag(tag)
            if norm_tag:
                where_clauses.append(
                    "EXISTS (SELECT 1 FROM tags t WHERE t.doc_path = d.path AND t.tag = ?)"
                )
                params.append(norm_tag)

        if path_prefix:
            clean_prefix = path_prefix.replace("\\", "/").strip().lstrip("/")
            if clean_prefix:
                where_clauses.append("d.path LIKE ?")
                params.append(f"{clean_prefix}%")

        sql = f"""
            SELECT
                d.path,
                d.title,
                d.summary,
                d.content,
                d.tags_json,
                d.headings_json,
                d.word_count,
                d.mtime_ns,
                bm25(documents_fts, 0.0, 6.0, 3.0, 4.0, 1.0) AS rank
            FROM documents_fts
            JOIN documents d ON d.path = documents_fts.path
            WHERE {" AND ".join(where_clauses)}
            ORDER BY rank ASC, d.mtime_ns DESC
            LIMIT ?
        """
        params.append(limit)

        results: list[dict[str, Any]] = []
        with self._connect() as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return []

        for row in rows:
            headings = [h["text"] for h in json.loads(row["headings_json"])[:6]]
            tags = json.loads(row["tags_json"])
            # bm25() returns negative values where more negative = better match; invert for readability
            score = round(-float(row["rank"]), 4)
            results.append(
                {
                    "path": row["path"],
                    "title": row["title"],
                    "score": score,
                    "tags": tags,
                    "headings": headings,
                    "snippet": _extract_snippet(row["content"], query),
                    "word_count": row["word_count"],
                }
            )
        return results

    def get_note(
        self,
        path: str,
        heading: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        max_chars: int = 20000,
    ) -> dict[str, Any]:
        """Read a single note safely by vault-relative path with strict boundary checks."""
        resolved, norm_rel = safe_resolve_vault_path(
            self.vault_root, path, self._ignore_patterns
        )
        if not resolved.exists() or not resolved.is_file():
            raise FileNotFoundError(f"Note not found: {norm_rel}")
        if resolved.suffix.lower() not in MARKDOWN_EXTENSIONS:
            raise PathAccessError(
                "Only Markdown files (.md, .markdown) can be read via vb_get."
            )

        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        parsed = parse_markdown(raw_text, norm_rel)

        all_lines = raw_text.splitlines()
        total_lines = len(all_lines)
        selected_text = raw_text
        line_range = [1, total_lines]

        if heading:
            target_h = heading.strip().lower()
            matched_idx: int | None = None
            for idx, h in enumerate(parsed.headings):
                if h.text.lower() == target_h or h.slug == _slugify(target_h):
                    matched_idx = idx
                    break
            if matched_idx is None:
                for idx, h in enumerate(parsed.headings):
                    if target_h in h.text.lower():
                        matched_idx = idx
                        break
            if matched_idx is not None:
                start_h = parsed.headings[matched_idx]
                sec_start = start_h.line
                sec_end = total_lines
                for nxt in parsed.headings[matched_idx + 1 :]:
                    if nxt.level <= start_h.level:
                        sec_end = nxt.line - 1
                        break
                selected_text = "\n".join(all_lines[sec_start - 1 : sec_end])
                line_range = [sec_start, sec_end]
            else:
                raise KeyError(f"Heading not found in {norm_rel}: {heading}")
        elif start_line is not None or end_line is not None:
            s_line = max(1, int(start_line or 1))
            e_line = min(total_lines, int(end_line or total_lines))
            if s_line > e_line and total_lines > 0:
                s_line, e_line = e_line, s_line
            selected_text = "\n".join(all_lines[s_line - 1 : e_line])
            line_range = [s_line, e_line]

        max_chars = max(200, min(int(max_chars), 100000))
        truncated = len(selected_text) > max_chars
        if truncated:
            selected_text = selected_text[:max_chars]

        return {
            "path": norm_rel,
            "title": parsed.title,
            "frontmatter": parsed.frontmatter,
            "tags": parsed.tags,
            "headings": [h.to_dict() for h in parsed.headings],
            "links": [lk.to_dict() for lk in parsed.links],
            "word_count": parsed.word_count,
            "total_lines": total_lines,
            "line_range": line_range,
            "truncated": truncated,
            "content": selected_text,
        }

    def related(self, path: str, limit: int = 10) -> dict[str, Any]:
        """Find outgoing links, backlinks, shared-tag notes, and folder peers for a note."""
        self.ensure_indexed()
        limit = max(1, min(int(limit), 50))

        # First enforce strict boundary validation on the provided path
        _, norm_rel = safe_resolve_vault_path(self.vault_root, path, self._ignore_patterns)

        with self._connect() as conn:
            doc = conn.execute(
                "SELECT path, title, stem, tags_json FROM documents WHERE path = ?",
                (norm_rel,),
            ).fetchone()

            if doc is None:
                raise FileNotFoundError(f"Note is not in the index: {norm_rel}")

            doc_tags = set(json.loads(doc["tags_json"]))

            # Outgoing links
            outgoing_rows = conn.execute(
                """
                SELECT l.target_raw, l.target_path, l.alias, d.title AS target_title
                FROM links l
                LEFT JOIN documents d ON d.path = l.target_path
                WHERE l.source_path = ?
                """,
                (norm_rel,),
            ).fetchall()

            outgoing = [
                {
                    "raw": r["target_raw"],
                    "path": r["target_path"],
                    "title": r["target_title"],
                    "alias": r["alias"],
                    "resolved": r["target_path"] is not None,
                }
                for r in outgoing_rows
            ]

            # Incoming backlinks
            backlink_rows = conn.execute(
                """
                SELECT DISTINCT l.source_path, d.title, d.summary
                FROM links l
                JOIN documents d ON d.path = l.source_path
                WHERE l.target_path = ? AND l.source_path != ?
                ORDER BY d.mtime_ns DESC
                LIMIT ?
                """,
                (norm_rel, norm_rel, limit),
            ).fetchall()

            backlinks = [
                {
                    "path": r["source_path"],
                    "title": r["title"],
                    "summary": r["summary"],
                }
                for r in backlink_rows
            ]

            # Shared-tag neighbors
            shared_tag_notes: list[dict[str, Any]] = []
            if doc_tags:
                placeholders = ",".join("?" for _ in doc_tags)
                st_rows = conn.execute(
                    f"""
                    SELECT
                        t.doc_path AS path,
                        d.title,
                        d.summary,
                        COUNT(DISTINCT t.tag) AS shared_count,
                        GROUP_CONCAT(DISTINCT t.tag) AS shared_tags
                    FROM tags t
                    JOIN documents d ON d.path = t.doc_path
                    WHERE t.tag IN ({placeholders}) AND t.doc_path != ?
                    GROUP BY t.doc_path
                    ORDER BY shared_count DESC, d.mtime_ns DESC
                    LIMIT ?
                    """,
                    (*sorted(doc_tags), norm_rel, limit),
                ).fetchall()
                for r in st_rows:
                    shared_tag_notes.append(
                        {
                            "path": r["path"],
                            "title": r["title"],
                            "shared_tags": sorted((r["shared_tags"] or "").split(",")),
                            "shared_count": r["shared_count"],
                            "summary": r["summary"],
                        }
                    )

            # Same-folder peers
            parent_dir = str(Path(norm_rel).parent)
            if parent_dir == ".":
                peer_rows = conn.execute(
                    """
                    SELECT path, title, summary
                    FROM documents
                    WHERE path != ? AND path NOT LIKE '%/%'
                    ORDER BY mtime_ns DESC
                    LIMIT ?
                    """,
                    (norm_rel, limit),
                ).fetchall()
            else:
                prefix = f"{parent_dir}/"
                peer_rows = conn.execute(
                    """
                    SELECT path, title, summary
                    FROM documents
                    WHERE path != ? AND path LIKE ? AND substr(path, ?) NOT LIKE '%/%'
                    ORDER BY mtime_ns DESC
                    LIMIT ?
                    """,
                    (norm_rel, f"{prefix}%", len(prefix) + 1, limit),
                ).fetchall()

            folder_peers = [
                {"path": r["path"], "title": r["title"], "summary": r["summary"]}
                for r in peer_rows
            ]

        # Build unified ranked recommendations
        scores: dict[str, dict[str, Any]] = {}

        def _add_candidate(p: str, title: str | None, weight: float, reason: str) -> None:
            if not p or p == norm_rel:
                return
            entry = scores.setdefault(
                p, {"path": p, "title": title or Path(p).stem, "score": 0.0, "reasons": []}
            )
            entry["score"] = round(entry["score"] + weight, 2)
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)

        for item in outgoing:
            if item["path"]:
                _add_candidate(item["path"], item["title"], 3.0, "outgoing_link")
        for item in backlinks:
            _add_candidate(item["path"], item["title"], 3.5, "backlink")
        for item in shared_tag_notes:
            _add_candidate(
                item["path"],
                item["title"],
                1.5 * item["shared_count"],
                f"shared_tags({','.join(item['shared_tags'][:3])})",
            )
        for item in folder_peers:
            _add_candidate(item["path"], item["title"], 1.0, "same_folder")

        ranked = sorted(scores.values(), key=lambda x: (-x["score"], x["path"]))[:limit]

        return {
            "path": norm_rel,
            "title": doc["title"],
            "outgoing_links": outgoing,
            "backlinks": backlinks,
            "shared_tag_notes": shared_tag_notes,
            "folder_peers": folder_peers,
            "related": ranked,
        }

    def brief(self, topic: str | None = None, max_notes: int = 8) -> dict[str, Any]:
        """Produce a compact, high-signal hot-start briefing of the vault or a topic."""
        self.ensure_indexed()
        max_notes = max(1, min(int(max_notes), 25))

        with self._connect() as conn:
            total_notes = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            total_links = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
            total_tags = conn.execute("SELECT COUNT(DISTINCT tag) FROM tags").fetchone()[0]
            last_indexed_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_indexed_at'"
            ).fetchone()
            last_indexed_at = last_indexed_row["value"] if last_indexed_row else None

            top_tags = [
                {"tag": r["tag"], "count": r["cnt"]}
                for r in conn.execute(
                    """
                    SELECT tag, COUNT(*) AS cnt
                    FROM tags
                    GROUP BY tag
                    ORDER BY cnt DESC, tag ASC
                    LIMIT 15
                    """
                ).fetchall()
            ]

            # Entry-point / MOC / README notes
            entry_rows = conn.execute(
                "SELECT path, stem, title, summary, tags_json FROM documents ORDER BY path ASC"
            ).fetchall()
            entry_notes: list[dict[str, Any]] = []
            for r in entry_rows:
                if r["stem"] in ENTRY_NOTE_STEMS:
                    entry_notes.append(
                        {
                            "path": r["path"],
                            "title": r["title"],
                            "summary": r["summary"],
                            "tags": json.loads(r["tags_json"]),
                        }
                    )
            entry_notes.sort(key=lambda x: (x["path"].count("/"), x["path"]))
            entry_notes = entry_notes[:max_notes]

            recent_notes = [
                {
                    "path": r["path"],
                    "title": r["title"],
                    "summary": r["summary"],
                    "tags": json.loads(r["tags_json"]),
                    "word_count": r["word_count"],
                }
                for r in conn.execute(
                    """
                    SELECT path, title, summary, tags_json, word_count
                    FROM documents
                    ORDER BY mtime_ns DESC
                    LIMIT ?
                    """,
                    (max_notes,),
                ).fetchall()
            ]

            # Top folder breakdown
            folder_counts: dict[str, int] = {}
            for r in conn.execute("SELECT path FROM documents"):
                parts = r["path"].split("/")
                bucket = parts[0] if len(parts) > 1 else "(root)"
                folder_counts[bucket] = folder_counts.get(bucket, 0) + 1
            folders = [
                {"folder": k, "notes": v}
                for k, v in sorted(folder_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
            ]

        result: dict[str, Any] = {
            "vault_name": self.vault_root.name,
            "stats": {
                "notes": total_notes,
                "links": total_links,
                "unique_tags": total_tags,
                "last_indexed_at": last_indexed_at,
            },
            "folders": folders,
            "top_tags": top_tags,
            "entry_notes": entry_notes,
            "recent_notes": recent_notes,
        }

        if topic and topic.strip():
            result["topic"] = topic.strip()
            result["topic_matches"] = self.search(topic.strip(), limit=max_notes)

        return result

    def status(self, check_stale: bool = True) -> dict[str, Any]:
        """Return index health, counts, SQLite FTS5 status, and optional staleness check."""
        db_exists = self.db_path.exists()
        db_size = self.db_path.stat().st_size if db_exists else 0

        indexed_notes = 0
        total_links = 0
        resolved_links = 0
        unique_tags = 0
        last_indexed_at: str | None = None
        schema_version: str | None = None

        if db_exists:
            with self._connect() as conn:
                indexed_notes = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                total_links = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
                resolved_links = conn.execute(
                    "SELECT COUNT(*) FROM links WHERE target_path IS NOT NULL"
                ).fetchone()[0]
                unique_tags = conn.execute("SELECT COUNT(DISTINCT tag) FROM tags").fetchone()[0]
                row_ts = conn.execute(
                    "SELECT value FROM meta WHERE key = 'last_indexed_at'"
                ).fetchone()
                last_indexed_at = row_ts["value"] if row_ts else None
                row_sv = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                schema_version = row_sv["value"] if row_sv else None

        stale_info: dict[str, Any] | None = None
        if check_stale and self.vault_root.is_dir():
            files, ignored_count = self.scan_markdown_files()
            stale_or_new = 0
            deleted = 0
            if db_exists:
                with self._connect() as conn:
                    existing = {
                        r["path"]: (r["mtime_ns"], r["size"])
                        for r in conn.execute("SELECT path, mtime_ns, size FROM documents")
                    }
                for rel_path, abs_path in files.items():
                    prev = existing.get(rel_path)
                    if prev is None:
                        stale_or_new += 1
                    else:
                        try:
                            st = abs_path.stat()
                            if st.st_mtime_ns != prev[0] or st.st_size != prev[1]:
                                stale_or_new += 1
                        except OSError:
                            stale_or_new += 1
                deleted = sum(1 for p in existing if p not in files)
            else:
                stale_or_new = len(files)

            stale_info = {
                "vault_markdown_files": len(files),
                "ignored_entries": ignored_count,
                "stale_or_new_files": stale_or_new,
                "deleted_files": deleted,
                "needs_reindex": (not db_exists) or stale_or_new > 0 or deleted > 0,
            }

        return {
            "vault_name": self.vault_root.name,
            "vault_exists": self.vault_root.is_dir(),
            "db_exists": db_exists,
            "db_size_bytes": db_size,
            "schema_version": schema_version or SCHEMA_VERSION,
            "sqlite_version": sqlite3.sqlite_version,
            "fts5_available": check_fts5_available(),
            "indexed_notes": indexed_notes,
            "total_links": total_links,
            "resolved_links": resolved_links,
            "unique_tags": unique_tags,
            "last_indexed_at": last_indexed_at,
            "ignored_dirs_default": sorted(DEFAULT_IGNORED_DIRS),
            "staleness": stale_info,
        }


def check_fts5_available() -> bool:
    """Check whether the current Python sqlite3 build supports FTS5."""
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(content)")
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False
