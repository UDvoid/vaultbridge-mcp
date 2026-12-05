"""Security tests: path traversal defense, symlink escapes, and sensitive exclusions."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from vaultbridge.indexer import PathAccessError, VaultIndex, safe_resolve_vault_path


class TestSecurityBoundaries(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir()

        # Outside secret file to test escape attempts
        self.outside_secret = self.root / "outside_secret.md"
        self.outside_secret.write_text("# Outside Secret\nTOP_SECRET_OUTSIDE_TOKEN\n", encoding="utf-8")

        # Normal allowed note
        (self.vault / "notes").mkdir()
        (self.vault / "notes" / "public.md").write_text(
            "# Public Note\nSafe content for testing.\n", encoding="utf-8"
        )
        (self.vault / "notes" / "script.py").write_text("print('not markdown')\n", encoding="utf-8")

        # Sensitive directories & files that MUST be ignored and blocked
        for rel, content in [
            (".git/notes.md", "# Git Internal\nGIT_SECRET_MARKER\n"),
            (".obsidian/workspace.md", "# Obsidian Internal\nOBSIDIAN_SECRET_MARKER\n"),
            (".vaultbridge/meta.md", "# VB Internal\nVB_INTERNAL_MARKER\n"),
            ("Credentials/api_keys.md", "# Keys\nCREDENTIAL_SECRET_MARKER\n"),
            ("credentials/nested/tokens.md", "# Nested Keys\nNESTED_CRED_MARKER\n"),
            (".secrets/keys.md", "# Hidden Secrets\nHIDDEN_SECRET_MARKER\n"),
            (".env", "API_KEY=ENV_SECRET_MARKER\n"),
            (".env.local", "SECRET=ENV_LOCAL_MARKER\n"),
            ("cert.pem", "PRIVATE KEY\n"),
            ("private.key", "PRIVATE KEY\n"),
        ]:
            p = self.vault / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        # Custom .vaultbridgeignore
        (self.vault / ".vaultbridgeignore").write_text("private_drafts/\n*.draft.md\n", encoding="utf-8")
        (self.vault / "private_drafts").mkdir()
        (self.vault / "private_drafts" / "diary.md").write_text(
            "# Private Diary\nDRAFT_IGNORE_MARKER\n", encoding="utf-8"
        )
        (self.vault / "notes" / "secret.draft.md").write_text(
            "# Secret Draft\nDRAFT_FILE_MARKER\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sensitive_dirs_and_files_excluded_from_index(self) -> None:
        idx = VaultIndex(self.vault)
        stats = idx.index()
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(stats.indexed, 1)

        for marker in [
            "GIT_SECRET_MARKER",
            "OBSIDIAN_SECRET_MARKER",
            "VB_INTERNAL_MARKER",
            "CREDENTIAL_SECRET_MARKER",
            "NESTED_CRED_MARKER",
            "HIDDEN_SECRET_MARKER",
            "ENV_SECRET_MARKER",
            "DRAFT_IGNORE_MARKER",
            "DRAFT_FILE_MARKER",
        ]:
            self.assertEqual(idx.search(marker), [], f"Sensitive marker leaked into FTS: {marker}")

    def test_path_traversal_and_sensitive_reads_blocked(self) -> None:
        idx = VaultIndex(self.vault)
        idx.index()

        forbidden_paths = [
            "../outside_secret.md",
            "notes/../../outside_secret.md",
            "notes\\..\\..\\outside_secret.md",
            str(self.outside_secret),
            "/etc/passwd",
            "C:\\Windows\\win.ini",
            "notes/public.md\x00.txt",
            "",
            "   ",
            ".git/notes.md",
            ".obsidian/workspace.md",
            ".vaultbridge/meta.md",
            "Credentials/api_keys.md",
            "credentials/nested/tokens.md",
            ".secrets/keys.md",
            ".env",
            ".env.local",
            "cert.pem",
            "private.key",
            "private_drafts/diary.md",
            "notes/secret.draft.md",
            "notes/script.py",
        ]

        for bad_path in forbidden_paths:
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(PathAccessError):
                    idx.get_note(bad_path)

    def test_symlink_escape_and_sensitive_symlink_blocked(self) -> None:
        outside_link = self.vault / "notes" / "escape_link.md"
        cred_link = self.vault / "notes" / "cred_link.md"
        outside_dir = self.root / "external_dir"
        outside_dir.mkdir()
        (outside_dir / "leaked.md").write_text("# Leaked\nSYMLINK_DIR_MARKER\n", encoding="utf-8")
        dir_link = self.vault / "linked_dir"

        try:
            os.symlink(self.outside_secret, outside_link)
            os.symlink(self.vault / "Credentials" / "api_keys.md", cred_link)
            os.symlink(outside_dir, dir_link)
        except OSError:
            self.skipTest("Symlinks are not supported in this environment.")

        idx = VaultIndex(self.vault)
        stats = idx.index()
        # Only notes/public.md should be indexed
        self.assertEqual(stats.scanned, 1)
        self.assertEqual(idx.search("TOP_SECRET_OUTSIDE_TOKEN"), [])
        self.assertEqual(idx.search("CREDENTIAL_SECRET_MARKER"), [])
        self.assertEqual(idx.search("SYMLINK_DIR_MARKER"), [])

        with self.assertRaises(PathAccessError):
            safe_resolve_vault_path(self.vault, "notes/escape_link.md")
        with self.assertRaises(PathAccessError):
            idx.get_note("notes/escape_link.md")
        with self.assertRaises(PathAccessError):
            idx.get_note("notes/cred_link.md")
        with self.assertRaises(PathAccessError):
            idx.related("notes/escape_link.md")


if __name__ == "__main__":
    unittest.main()
