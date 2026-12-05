"""CLI tests for `vaultbridge` subcommands: init, index, search, brief, doctor."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from vaultbridge.cli import main


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name)
        (self.vault / "README.md").write_text(
            "# Demo Vault\n\nWelcome to VaultBridge 演示知识库.\n#demo\n",
            encoding="utf-8",
        )
        (self.vault / "guide.md").write_text(
            "# Setup Guide\n\nRun vaultbridge doctor to verify SQLite FTS5.\nSee [[README]].\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_init_index_search_brief_doctor(self) -> None:
        # init
        rc, out, err = self._run_cli(["init", "--vault", str(self.vault), "--json"])
        self.assertEqual(rc, 0, err)
        init_data = json.loads(out)
        self.assertEqual(init_data["index_stats"]["indexed"], 2)
        self.assertTrue((self.vault / ".vaultbridge" / "config.json").is_file())

        # index (incremental skip)
        rc, out, err = self._run_cli(["index", "--vault", str(self.vault), "--json"])
        self.assertEqual(rc, 0, err)
        idx_data = json.loads(out)
        self.assertEqual(idx_data["skipped"], 2)

        # search (Chinese)
        rc, out, err = self._run_cli(["search", "演示知识库", "--vault", str(self.vault), "--json"])
        self.assertEqual(rc, 0, err)
        search_data = json.loads(out)
        self.assertEqual(search_data["count"], 1)
        self.assertEqual(search_data["results"][0]["path"], "README.md")

        # brief
        rc, out, err = self._run_cli(["brief", "--vault", str(self.vault), "--json"])
        self.assertEqual(rc, 0, err)
        brief_data = json.loads(out)
        self.assertEqual(brief_data["stats"]["notes"], 2)

        # doctor
        rc, out, err = self._run_cli(["doctor", "--vault", str(self.vault), "--json"])
        self.assertEqual(rc, 0, err)
        doc_data = json.loads(out)
        self.assertTrue(doc_data["healthy"])
        self.assertTrue(all(c["ok"] for c in doc_data["checks"]))


if __name__ == "__main__":
    unittest.main()
