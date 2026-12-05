"""Unit tests for Markdown parsing, incremental indexing, CJK/EN FTS5 search, and graph links."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from vaultbridge.indexer import VaultIndex, parse_markdown


class TestMarkdownParsing(unittest.TestCase):
    def test_frontmatter_headings_wikilinks_tags(self) -> None:
        doc = """\ufeff---
title: "System: Architecture Overview"
tags:
  - Architecture
  - 知识库/设计
published: true
version: 2
aliases: [Arch, Overview]
---

# Ignored Because Frontmatter Title Wins

Intro paragraph explaining [[MCP Protocol|MCP]] and [[SQLite FTS5#Ranking]] for #local-first #架构/检索.
Also ignore URL fragment https://example.com/docs#anchor and color #ff00aa and inline `[[CodeLink]] #not_a_tag`.
Ignore embed ![[diagram.png]] and self-anchor [[#Details]].

```markdown
# Not A Real Heading
[[FakeCodeLink]]
#fake_code_tag
```

## Details

Deep dive into bilingual search.
"""
        parsed = parse_markdown(doc, "docs/arch.md")
        self.assertEqual(parsed.title, "System: Architecture Overview")
        self.assertEqual(parsed.frontmatter["published"], True)
        self.assertEqual(parsed.frontmatter["version"], 2)
        self.assertEqual(parsed.frontmatter["aliases"], ["Arch", "Overview"])

        heading_texts = [(h.level, h.text) for h in parsed.headings]
        self.assertEqual(
            heading_texts,
            [(1, "Ignored Because Frontmatter Title Wins"), (2, "Details")],
        )

        link_targets = [(lk.target, lk.heading, lk.alias) for lk in parsed.links]
        self.assertEqual(
            link_targets,
            [("MCP Protocol", None, "MCP"), ("SQLite FTS5", "Ranking", None)],
        )

        self.assertIn("architecture", parsed.tags)
        self.assertIn("知识库/设计", parsed.tags)
        self.assertIn("local-first", parsed.tags)
        self.assertIn("架构/检索", parsed.tags)
        self.assertNotIn("anchor", parsed.tags)
        self.assertNotIn("ff00aa", parsed.tags)
        self.assertNotIn("not_a_tag", parsed.tags)
        self.assertNotIn("fake_code_tag", parsed.tags)


class TestIncrementalIndexingAndSearch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name)
        (self.vault / "projects").mkdir()
        (self.vault / "notes").mkdir()

        (self.vault / "README.md").write_text(
            "# Workspace Home\n\nCentral index linking to [[Architecture]] and [[量化风控]].\n#moc #home\n",
            encoding="utf-8",
        )
        (self.vault / "projects" / "Architecture.md").write_text(
            """---
title: VaultBridge Architecture
tags: [mcp, sqlite, architecture]
---

# VaultBridge Architecture

VaultBridge uses SQLite FTS5 for fast local retrieval.
Related: [[量化风控|Risk Guide]] and [[README]].

## Indexing Pipeline

Incremental mtime + sha256 scanning keeps latency low.

## Protocol Layer

JSON-RPC 2.0 over stdio transport.
""",
            encoding="utf-8",
        )
        (self.vault / "notes" / "量化风控.md").write_text(
            """---
title: 个人知识库与量化风控设计
tags: [量化, 风控, architecture]
---

# 个人知识库与量化风控设计

本文记录本地 MCP 知识库在量化交易风控规则检索中的实践。
参考 [[Architecture]] 了解底层索引设计。
""",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_incremental_index_mtime_and_sha256_skip(self) -> None:
        idx = VaultIndex(self.vault)

        # 1. Initial index
        st1 = idx.index()
        self.assertEqual(st1.scanned, 3)
        self.assertEqual(st1.indexed, 3)
        self.assertEqual(st1.updated, 0)
        self.assertEqual(st1.skipped, 0)
        self.assertEqual(st1.deleted, 0)

        # 2. Unchanged run skips all via fast mtime+size check
        st2 = idx.index()
        self.assertEqual(st2.indexed, 0)
        self.assertEqual(st2.updated, 0)
        self.assertEqual(st2.skipped, 3)

        # 3. Touch a file without changing content -> skipped via sha256 check
        target = self.vault / "README.md"
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns + 5_000_000_000, stat.st_mtime_ns + 5_000_000_000))
        st3 = idx.index()
        self.assertEqual(st3.indexed, 0)
        self.assertEqual(st3.updated, 0)
        self.assertEqual(st3.skipped, 3)

        # 4. Modify content -> updated == 1
        target.write_text(
            "# Workspace Home\n\nUpdated beacon token: AuroraSignal.\n",
            encoding="utf-8",
        )
        st4 = idx.index()
        self.assertEqual(st4.updated, 1)
        self.assertEqual(st4.skipped, 2)
        hits = idx.search("AuroraSignal")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], "README.md")

        # 5. Delete a file -> deleted == 1 and removed from FTS
        (self.vault / "notes" / "量化风控.md").unlink()
        st5 = idx.index()
        self.assertEqual(st5.deleted, 1)
        self.assertEqual(idx.search("交易风控"), [])

        # 6. Force reindex
        st6 = idx.index(force=True)
        self.assertEqual(st6.updated, 2)
        self.assertEqual(st6.skipped, 0)

    def test_bilingual_fts5_search_and_filters(self) -> None:
        idx = VaultIndex(self.vault)
        idx.index()

        # English term + prefix search
        en_hits = idx.search("SQLite retrieval")
        self.assertEqual(len(en_hits), 1)
        self.assertEqual(en_hits[0]["path"], "projects/Architecture.md")

        # 2-character Chinese query (fails in SQLite trigram, must work here; title+tag match ranks #1)
        zh2_hits = idx.search("风控")
        self.assertGreaterEqual(len(zh2_hits), 1)
        self.assertEqual(zh2_hits[0]["path"], "notes/量化风控.md")
        self.assertIn("风控", zh2_hits[0]["snippet"])

        # Unique 2-character Chinese query
        zh2_unique = idx.search("规则")
        self.assertEqual(len(zh2_unique), 1)
        self.assertEqual(zh2_unique[0]["path"], "notes/量化风控.md")

        # Multi-character Chinese phrase
        zh_phrase = idx.search("个人知识库")
        self.assertEqual(len(zh_phrase), 1)
        self.assertEqual(zh_phrase[0]["path"], "notes/量化风控.md")

        # Mixed English + Chinese query
        mixed_hits = idx.search("MCP 知识库")
        self.assertEqual(len(mixed_hits), 1)
        self.assertEqual(mixed_hits[0]["path"], "notes/量化风控.md")

        # Tag filter
        tag_hits = idx.search("Architecture", tag="mcp")
        self.assertEqual([h["path"] for h in tag_hits], ["projects/Architecture.md"])

        # Path prefix filter
        prefix_hits = idx.search("Architecture", path_prefix="notes/")
        self.assertEqual([h["path"] for h in prefix_hits], ["notes/量化风控.md"])

        # Punctuation safety (should never raise sqlite3.OperationalError)
        self.assertIsInstance(idx.search("C++ (foo:bar) [test]*"), list)

    def test_related_graph_and_get_heading_slice(self) -> None:
        idx = VaultIndex(self.vault)
        idx.index()

        rel = idx.related("projects/Architecture.md")
        outgoing_paths = {item["path"] for item in rel["outgoing_links"]}
        backlink_paths = {item["path"] for item in rel["backlinks"]}
        self.assertIn("notes/量化风控.md", outgoing_paths)
        self.assertIn("README.md", outgoing_paths)
        self.assertIn("README.md", backlink_paths)
        self.assertIn("notes/量化风控.md", backlink_paths)
        self.assertTrue(len(rel["shared_tag_notes"]) >= 1)

        # Heading slicing via get_note
        sec = idx.get_note("projects/Architecture.md", heading="Indexing Pipeline")
        self.assertIn("mtime + sha256", sec["content"])
        self.assertNotIn("JSON-RPC 2.0", sec["content"])

        # Brief with topic
        brief = idx.brief(topic="风控")
        self.assertEqual(brief["stats"]["notes"], 3)
        self.assertTrue(any(n["path"] == "README.md" for n in brief["entry_notes"]))
        self.assertEqual(brief["topic_matches"][0]["path"], "notes/量化风控.md")


if __name__ == "__main__":
    unittest.main()
