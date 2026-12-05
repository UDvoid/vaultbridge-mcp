"""Command-line interface for VaultBridge MCP Core (`vaultbridge`)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .indexer import (
    DEFAULT_IGNORED_DIRS,
    PathAccessError,
    VaultIndex,
    check_fts5_available,
    safe_resolve_vault_path,
)
from .server import VaultBridgeServer


def _resolve_vault(arg_vault: str | None) -> Path:
    raw = arg_vault or os.environ.get("VAULTBRIDGE_VAULT") or "."
    return Path(raw).expanduser().resolve()


def _resolve_db(arg_db: str | None) -> Path | None:
    raw = arg_db or os.environ.get("VAULTBRIDGE_DB")
    return Path(raw).expanduser().resolve() if raw else None


def _cmd_init(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    if not vault.exists():
        if args.create:
            vault.mkdir(parents=True, exist_ok=True)
        else:
            print(
                f"Error: vault directory does not exist: {vault} (pass --create to create it)",
                file=sys.stderr,
            )
            return 1
    if not vault.is_dir():
        print(f"Error: vault path is not a directory: {vault}", file=sys.stderr)
        return 1

    meta_dir = vault / ".vaultbridge"
    meta_dir.mkdir(parents=True, exist_ok=True)
    config_path = meta_dir / "config.json"
    if not config_path.exists():
        config_data = {
            "version": __version__,
            "ignored_dirs": sorted(DEFAULT_IGNORED_DIRS),
        }
        config_path.write_text(
            json.dumps(config_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    idx = VaultIndex(vault, db_path=_resolve_db(args.db))
    stats = None if args.no_index else idx.index(force=False).to_dict()

    payload = {
        "vault": str(vault),
        "config": str(config_path),
        "db": str(idx.db_path),
        "index_stats": stats,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"Initialized VaultBridge in: {vault}")
    print(f"Config: {config_path}")
    print(f"Index DB: {idx.db_path}")
    if stats is not None:
        print(
            f"Indexed: {stats['indexed']} new, {stats['updated']} updated, "
            f"{stats['skipped']} skipped, {stats['deleted']} deleted "
            f"({stats['duration_ms']} ms)"
        )
    print("\nNext step — add to your MCP client config:")
    snippet = {
        "mcpServers": {
            "vaultbridge": {
                "command": "vaultbridge",
                "args": ["serve", "--vault", str(vault)],
            }
        }
    }
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    if not vault.is_dir():
        print(f"Error: vault directory not found: {vault}", file=sys.stderr)
        return 1

    idx = VaultIndex(vault, db_path=_resolve_db(args.db))
    stats = idx.index(force=bool(args.force)).to_dict()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0

    print(
        f"Vault indexed ({stats['duration_ms']} ms): "
        f"scanned={stats['scanned']} new={stats['indexed']} "
        f"updated={stats['updated']} skipped={stats['skipped']} "
        f"deleted={stats['deleted']} ignored={stats['ignored']}"
    )
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    if not vault.is_dir():
        print(f"Error: vault directory not found: {vault}", file=sys.stderr)
        return 1

    idx = VaultIndex(vault, db_path=_resolve_db(args.db))
    hits = idx.search(
        query=args.query,
        limit=args.limit,
        tag=args.tag,
        path_prefix=args.path_prefix,
    )

    if args.json:
        print(
            json.dumps(
                {"query": args.query, "count": len(hits), "results": hits},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not hits:
        print(f"No matches for: {args.query}")
        return 0

    for rank, item in enumerate(hits, start=1):
        tag_str = f"  [{', '.join('#' + t for t in item['tags'][:5])}]" if item["tags"] else ""
        print(f"{rank}. {item['title']}  ({item['path']})  score={item['score']}{tag_str}")
        if item["snippet"]:
            print(f"   {item['snippet']}")
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    if not vault.is_dir():
        print(f"Error: vault directory not found: {vault}", file=sys.stderr)
        return 1

    idx = VaultIndex(vault, db_path=_resolve_db(args.db))
    data = idx.brief(topic=args.topic, max_notes=args.max_notes)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    st = data["stats"]
    print(f"# Vault Brief: {data['vault_name']}")
    print(
        f"Notes: {st['notes']} | Links: {st['links']} | "
        f"Tags: {st['unique_tags']} | Last Indexed: {st['last_indexed_at'] or 'never'}"
    )

    if data["folders"]:
        folder_line = ", ".join(f"{f['folder']} ({f['notes']})" for f in data["folders"][:8])
        print(f"Folders: {folder_line}")

    if data["top_tags"]:
        tag_line = ", ".join(f"#{t['tag']} ({t['count']})" for t in data["top_tags"][:10])
        print(f"Top Tags: {tag_line}")

    if data["entry_notes"]:
        print("\nEntry / MOC Notes:")
        for n in data["entry_notes"]:
            print(f"  - {n['path']} — {n['title']}")

    if data.get("topic_matches"):
        print(f"\nTopic Matches ({data['topic']}):")
        for m in data["topic_matches"]:
            print(f"  - {m['path']} — {m['title']} (score={m['score']})")

    if data["recent_notes"]:
        print("\nRecent Notes:")
        for n in data["recent_notes"]:
            print(f"  - {n['path']} — {n['title']}")

    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    if not vault.is_dir():
        print(f"Error: vault directory not found: {vault}", file=sys.stderr)
        return 1

    server = VaultBridgeServer(
        vault_root=vault,
        db_path=_resolve_db(args.db),
        auto_index=not bool(args.no_auto_index),
    )
    try:
        server.run_stdio()
    except KeyboardInterrupt:
        return 0
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    vault = _resolve_vault(args.vault)
    idx = VaultIndex(vault, db_path=_resolve_db(args.db))

    checks: list[dict[str, Any]] = []
    all_ok = True

    py_ok = sys.version_info >= (3, 10)
    checks.append(
        {
            "name": "python_version",
            "ok": py_ok,
            "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} (requires >=3.10)",
        }
    )
    all_ok &= py_ok

    fts5_ok = check_fts5_available()
    checks.append(
        {
            "name": "sqlite_fts5",
            "ok": fts5_ok,
            "detail": f"SQLite {sqlite3.sqlite_version}, FTS5={'available' if fts5_ok else 'missing'}",
        }
    )
    all_ok &= fts5_ok

    vault_ok = vault.is_dir() and os.access(vault, os.R_OK)
    checks.append(
        {
            "name": "vault_readable",
            "ok": vault_ok,
            "detail": str(vault) if vault_ok else f"Not readable or missing: {vault}",
        }
    )
    all_ok &= vault_ok

    # Verify security guards reject traversal & sensitive paths
    sec_probes = ["../outside.md", ".git/config", ".obsidian/app.json", "Credentials/secret.md", ".env"]
    sec_blocked = True
    for probe in sec_probes:
        try:
            safe_resolve_vault_path(vault, probe)
            sec_blocked = False
            break
        except PathAccessError:
            pass
    checks.append(
        {
            "name": "path_security_guard",
            "ok": sec_blocked,
            "detail": "Path traversal and sensitive-path exclusions active" if sec_blocked else "Security probe failed",
        }
    )
    all_ok &= sec_blocked

    status_info: dict[str, Any] | None = None
    if vault_ok:
        status_info = idx.status(check_stale=True)
        db_ok = True
        db_detail = "Index not built yet (run `vaultbridge index`)"
        if idx.db_path.exists():
            try:
                conn = sqlite3.connect(str(idx.db_path))
                try:
                    res = conn.execute("PRAGMA integrity_check").fetchone()
                    db_ok = bool(res and res[0] == "ok")
                    db_detail = (
                        f"OK ({status_info['indexed_notes']} notes, {status_info['db_size_bytes']} bytes)"
                        if db_ok
                        else f"Integrity check failed: {res}"
                    )
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                db_ok = False
                db_detail = f"SQLite error: {exc}"
        checks.append({"name": "index_db", "ok": db_ok, "detail": db_detail})
        all_ok &= db_ok

    report = {
        "version": __version__,
        "healthy": all_ok,
        "checks": checks,
        "status": status_info,
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all_ok else 1

    print(f"VaultBridge Doctor (v{__version__})")
    for chk in checks:
        badge = "PASS" if chk["ok"] else "FAIL"
        print(f"  [{badge}] {chk['name']}: {chk['detail']}")
    if status_info and status_info.get("staleness"):
        st = status_info["staleness"]
        print(
            f"  [INFO] staleness: {st['vault_markdown_files']} md files, "
            f"{st['stale_or_new_files']} new/modified, {st['deleted_files']} deleted"
        )
    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vaultbridge",
        description="Zero-dependency local-first MCP server for Markdown and Obsidian vaults.",
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}"
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser("init", help="Initialize VaultBridge in a vault directory.")
    p_init.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_init.add_argument("--db", help="Custom SQLite index path.")
    p_init.add_argument("--create", action="store_true", help="Create vault directory if missing.")
    p_init.add_argument("--no-index", action="store_true", help="Skip initial indexing.")
    p_init.add_argument("--json", action="store_true", help="Output JSON.")
    p_init.set_defaults(func=_cmd_init)

    # index
    p_index = subparsers.add_parser("index", help="Build or incrementally update the FTS5 index.")
    p_index.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_index.add_argument("--db", help="Custom SQLite index path.")
    p_index.add_argument("--force", action="store_true", help="Force full re-index of all files.")
    p_index.add_argument("--json", action="store_true", help="Output JSON.")
    p_index.set_defaults(func=_cmd_index)

    # search
    p_search = subparsers.add_parser("search", help="Search vault notes using SQLite FTS5.")
    p_search.add_argument("query", help="Search query (English, Chinese, or mixed).")
    p_search.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_search.add_argument("--db", help="Custom SQLite index path.")
    p_search.add_argument("--tag", help="Filter results by tag.")
    p_search.add_argument("--path-prefix", help="Filter results by relative folder/path prefix.")
    p_search.add_argument("--limit", "-n", type=int, default=10, help="Max results (default: 10).")
    p_search.add_argument("--json", action="store_true", help="Output JSON.")
    p_search.set_defaults(func=_cmd_search)

    # brief
    p_brief = subparsers.add_parser("brief", help="Show a high-signal vault or topic briefing.")
    p_brief.add_argument("topic", nargs="?", default=None, help="Optional topic focus.")
    p_brief.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_brief.add_argument("--db", help="Custom SQLite index path.")
    p_brief.add_argument("--max-notes", type=int, default=8, help="Max notes per section.")
    p_brief.add_argument("--json", action="store_true", help="Output JSON.")
    p_brief.set_defaults(func=_cmd_brief)

    # serve
    p_serve = subparsers.add_parser("serve", help="Run the MCP stdio JSON-RPC 2.0 server.")
    p_serve.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_serve.add_argument("--db", help="Custom SQLite index path.")
    p_serve.add_argument(
        "--no-auto-index",
        action="store_true",
        help="Do not automatically run incremental index on MCP initialize.",
    )
    p_serve.set_defaults(func=_cmd_serve)

    # doctor
    p_doctor = subparsers.add_parser("doctor", help="Diagnose environment, FTS5, and vault health.")
    p_doctor.add_argument("--vault", "-v", help="Path to Markdown/Obsidian vault (default: .)")
    p_doctor.add_argument("--db", help="Custom SQLite index path.")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
