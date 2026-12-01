"""MCP server exposing WeChat group sync, signal query, and voice-preserving chat export."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import tracker

mcp = FastMCP("wechat-sync")


@mcp.tool()
def get_sync_status(root: str | None = None) -> dict[str, Any]:
    """Return current local workspace sync health, WAL fallback count, tracked group count, and output file paths."""
    return tracker.get_status(tracker.resolve_root(root))


@mcp.tool()
def refresh_wechat_signals(
    root: str | None = None,
    days: int = 7,
    im_mcp_src: str | None = None,
    keys_file: str | None = None,
    app_db: str | None = None,
    track_all: bool = False,
) -> dict[str, Any]:
    """Refresh WeChat project signals via im-mcp (decrypt -> WAL check -> ETL -> project.db -> signals.json + board.html)."""
    return tracker.refresh_workspace(
        tracker.resolve_root(root),
        days=days,
        im_mcp_src=im_mcp_src,
        keys_file=keys_file,
        app_db=app_db,
        track_all=track_all,
    )


@mcp.tool()
def discover_wechat_groups(
    root: str | None = None,
    days: int = 30,
    im_mcp_src: str | None = None,
    keys_file: str | None = None,
    app_db: str | None = None,
) -> dict[str, Any]:
    """Discover all available WeChat group chats from the local im-mcp snapshot so users can select or track all."""
    return tracker.discover_groups(
        tracker.resolve_root(root),
        days=days,
        im_mcp_src=im_mcp_src,
        keys_file=keys_file,
        app_db=app_db,
    )


@mcp.tool()
def list_tracked_projects(root: str | None = None) -> dict[str, Any]:
    """List configured tracked WeChat groups and their mapped project names."""
    ws = tracker.resolve_root(root)
    projects = tracker.load_projects(ws)
    by_project: dict[str, list[dict[str, str]]] = {}
    for item in projects:
        by_project.setdefault(item["project"], []).append(item)
    return {
        "root": str(ws),
        "group_count": len(projects),
        "project_count": len(by_project),
        "groups": projects,
        "projects": [{"project": k, "groups": v} for k, v in by_project.items()],
    }


@mcp.tool()
def get_project_signals(
    root: str | None = None,
    days: int = 7,
    project: str | None = None,
    group_id: str | None = None,
    kind: str | None = None,
    sender: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Query extracted project signals (blockers, deadlines, actions, milestones) with speaker attribution."""
    return tracker.query_signals(
        tracker.resolve_root(root),
        days=days,
        project=project,
        group_id=group_id,
        kind=kind,
        sender=sender,
        status=status,
        limit=limit,
    )


@mcp.tool()
def add_or_update_tracked_group(
    group_id: str,
    group_name: str,
    project_name: str,
    root: str | None = None,
) -> dict[str, Any]:
    """Add a WeChat group to projects.json or update its project mapping."""
    return tracker.upsert_tracked_group(tracker.resolve_root(root), group_id, group_name, project_name)


@mcp.tool()
def mark_signal_status(
    uid: str,
    status: str,
    root: str | None = None,
) -> dict[str, Any]:
    """Update a signal's triage status (pending, reviewed, dismissed)."""
    return tracker.update_signal_status(tracker.resolve_root(root), uid, status)


@mcp.tool()
def save_group_digest(
    group_id: str,
    discussion_summary: str,
    key_points: list[str] | None = None,
    relevance_note: str = "",
    my_next_step: str = "",
    root: str | None = None,
) -> dict[str, Any]:
    """Save an Agent-synthesized discussion summary and personal relevance note for a tracked WeChat group, and rebuild board outputs."""
    ws = tracker.resolve_root(root)
    res = tracker.upsert_group_digest(
        ws,
        group_id,
        discussion_summary=discussion_summary,
        key_points=key_points or [],
        relevance_note=relevance_note,
        my_next_step=my_next_step,
        source="agent",
    )
    tracker.rebuild_outputs_from_db(ws)
    return res


@mcp.tool()
def upsert_wechat_event(
    event_id: str,
    group_id: str,
    title: str,
    project: str = "",
    category: str = "进展追踪",
    status: str = "tracking",
    priority: str = "medium",
    relevance: str = "高相关",
    owner: str = "",
    due_text: str = "",
    summary: str = "",
    next_action: str = "",
    timeline: list[dict[str, str]] | None = None,
    root: str | None = None,
) -> dict[str, Any]:
    """Create or update a structured tracked event distilled from WeChat group discussions, and rebuild board outputs."""
    ws = tracker.resolve_root(root)
    res = tracker.upsert_tracked_event(
        ws,
        event_id=event_id,
        group_id=group_id,
        project=project,
        title=title,
        category=category,
        status=status,
        priority=priority,
        relevance=relevance,
        owner=owner,
        due_text=due_text,
        summary=summary,
        next_action=next_action,
        timeline=timeline or [],
        source="agent",
    )
    tracker.rebuild_outputs_from_db(ws)
    return res


@mcp.tool()
def export_session_chat(
    app_db: str,
    decrypted_dir: str,
    session: str,
    start_date: str,
    end_date: str,
    out_dir: str,
    copy_files: bool = False,
    account_dir: str | None = None,
) -> dict[str, Any]:
    """Export a WeChat session into HTML/TXT/CSV with playable WAV voice messages (never auto-transcribes)."""
    cmd = [
        sys.executable,
        "-m",
        "wechat_sync_kit.export_wechat",
        "--app-db",
        app_db,
        "--decrypted-dir",
        decrypted_dir,
        "--session",
        session,
        "--start",
        start_date,
        "--end",
        end_date,
        "--out",
        out_dir,
    ]
    if copy_files and account_dir:
        cmd.extend(["--copy-files", "--account-dir", account_dir])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    summary_path = Path(out_dir) / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else None
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "out_dir": str(Path(out_dir).resolve()),
        "summary": summary,
        "stdout": proc.stdout[-1200:],
        "stderr": proc.stderr[-1200:],
    }


def main() -> int:
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
