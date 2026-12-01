"""Unified CLI for wechat-sync-kit."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import tracker


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-sync",
        description="Local-first WeChat project sync, signal extraction, voice export, and MCP server.",
    )
    parser.add_argument("--root", default=None, help="Workspace directory (default: WECHAT_SYNC_ROOT or ~/Library/Application Support/WeChat Sync Kit)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-config", help="Initialize private workspace and sample projects.json")

    p_ref = sub.add_parser("refresh", help="Run im-mcp decrypt + WAL check + index ETL + incremental signal sync")
    p_ref.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    p_ref.add_argument("--im-mcp-src", default=None, help="Path to im-mcp/src directory")
    p_ref.add_argument("--keys-file", default=None, help="Path to keys.json (default: <root>/keys.json)")
    p_ref.add_argument("--app-db", default=None, help="Optional existing app.db index (skips decrypt step)")
    p_ref.add_argument("--allow-custom-source", action="store_true", help="Allow _db_dir outside macOS default xwechat_files")
    p_ref.add_argument("--track-all", action="store_true", help="Auto-add and track all active WeChat rooms within --days (0 = all)")

    p_disc = sub.add_parser("discover-groups", help="Scan and cache all available WeChat rooms into rooms_cache.json")
    p_disc.add_argument("--days", type=int, default=30, help="Only rooms active in last N days (0 = all rooms)")
    p_disc.add_argument("--im-mcp-src", default=None)
    p_disc.add_argument("--keys-file", default=None)
    p_disc.add_argument("--app-db", default=None)
    p_disc.add_argument("--allow-custom-source", action="store_true")

    sub.add_parser("status", help="Show workspace sync status and artifact paths")

    p_sig = sub.add_parser("signals", help="Query extracted project signals")
    p_sig.add_argument("--days", type=int, default=7)
    p_sig.add_argument("--project", default=None)
    p_sig.add_argument("--group-id", default=None)
    p_sig.add_argument("--kind", default=None)
    p_sig.add_argument("--sender", default=None)
    p_sig.add_argument("--status", default=None)
    p_sig.add_argument("--limit", type=int, default=50)

    p_grp = sub.add_parser("add-group", help="Add or update a tracked group mapping")
    p_grp.add_argument("--group-id", required=True)
    p_grp.add_argument("--group-name", required=True)
    p_grp.add_argument("--project", required=True)

    p_demo = sub.add_parser("demo", help="Generate privacy-free demo data, signals.json, and board.html")
    p_demo.add_argument("--out-dir", default=None, help="Optional custom directory for demo output")

    p_exp = sub.add_parser("export", help="Export a single session with playable WAV voice messages")
    p_exp.add_argument("--app-db", required=True)
    p_exp.add_argument("--decrypted-dir", required=True)
    p_exp.add_argument("--session", required=True)
    p_exp.add_argument("--start", required=True)
    p_exp.add_argument("--end", required=True)
    p_exp.add_argument("--out", required=True)
    p_exp.add_argument("--copy-files", action="store_true")
    p_exp.add_argument("--account-dir", default=None)

    sub.add_parser("mcp", help="Start the stdio MCP server (wechat-sync-mcp)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = tracker.resolve_root(args.root)

    if args.command == "init-config":
        _print_json(tracker.init_workspace(root))
        return 0
    if args.command == "refresh":
        res = tracker.refresh_workspace(
            root,
            days=args.days,
            im_mcp_src=args.im_mcp_src,
            keys_file=args.keys_file,
            app_db=args.app_db,
            allow_custom_source=args.allow_custom_source,
            track_all=args.track_all,
        )
        _print_json(res)
        return int(res.get("exit_code", 0))
    if args.command == "discover-groups":
        _print_json(
            tracker.discover_groups(
                root,
                days=args.days,
                im_mcp_src=args.im_mcp_src,
                keys_file=args.keys_file,
                app_db=args.app_db,
                allow_custom_source=args.allow_custom_source,
            )
        )
        return 0
    if args.command == "status":
        _print_json(tracker.get_status(root))
        return 0
    if args.command == "signals":
        _print_json(
            tracker.query_signals(
                root,
                days=args.days,
                project=args.project,
                group_id=args.group_id,
                kind=args.kind,
                sender=args.sender,
                status=args.status,
                limit=args.limit,
            )
        )
        return 0
    if args.command == "add-group":
        _print_json(tracker.upsert_tracked_group(root, args.group_id, args.group_name, args.project))
        return 0
    if args.command == "demo":
        target = Path(args.out_dir).expanduser().resolve() if args.out_dir else root
        _print_json(tracker.generate_demo(target))
        return 0
    if args.command == "export":
        cmd = [
            sys.executable,
            "-m",
            "wechat_sync_kit.export_wechat",
            "--app-db",
            args.app_db,
            "--decrypted-dir",
            args.decrypted_dir,
            "--session",
            args.session,
            "--start",
            args.start,
            "--end",
            args.end,
            "--out",
            args.out,
        ]
        if args.copy_files:
            cmd.append("--copy-files")
            if args.account_dir:
                cmd.extend(["--account-dir", args.account_dir])
        return subprocess.run(cmd, check=False).returncode
    if args.command == "mcp":
        from .mcp_server import main as run_mcp

        return run_mcp()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
