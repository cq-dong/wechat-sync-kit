"""Core local-first WeChat project sync engine backed by im-mcp."""

from __future__ import annotations

import contextlib
import fcntl
import importlib
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .board_renderer import render_html_board

DEFAULT_ROOT = Path.home() / "Library" / "Application Support" / "WeChat Sync Kit"
TZ = ZoneInfo("Asia/Shanghai")

BLOCKER = re.compile(r"阻塞|卡住|还没解决|延期|推迟|取消|暂时无法|故障|回滚")
DEADLINE = re.compile(r"截止|截至|报名结束|提交时间|最晚.{0,12}(?:前|交|发|提交)|DDL|deadline", re.IGNORECASE)
TIME_HINT = re.compile(r"\d{1,2}[月日号点:：]|[今明后]天|周[一二三四五六日天]|\d{1,2}[/.-]\d{1,2}")
ACTION = re.compile(r"(?:请|记得|务必|我来|我会|麻烦|需要).{0,16}(?:完成|提交|补充|确认|填写|发给|发送|报名|上传|准备|核对|更新)")
UPDATE = re.compile(r"流程调整|入选名单|结果公布|场地变更|审核通过|审核结果|已发布|已确定|正式开始|上线完成")


def classify(text: str) -> str | None:
    if not text:
        return None
    if BLOCKER.search(text):
        return "风险或变更候选"
    if DEADLINE.search(text):
        return "截止候选"
    if ACTION.search(text):
        return "行动候选"
    if UPDATE.search(text) or (TIME_HINT.search(text) and re.search(r"签到|开幕|路演|答辩|培训|评审|发版|验收", text)):
        return "里程碑候选"
    return None


def format_ts(value: int | None) -> str:
    return datetime.fromtimestamp(value, TZ).strftime("%Y-%m-%d %H:%M:%S") if value else "无"


def resolve_root(root: str | Path | None = None) -> Path:
    raw = root or os.environ.get("WECHAT_SYNC_ROOT")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_ROOT


def resolve_im_mcp_src(im_mcp_src: str | Path | None = None, root: Path | None = None) -> Path | None:
    candidates = []
    if im_mcp_src:
        candidates.append(Path(im_mcp_src).expanduser())
    env_src = os.environ.get("WECHAT_IM_MCP_SRC")
    if env_src:
        candidates.append(Path(env_src).expanduser())
    if root:
        candidates.append(root / "runtime" / "source" / "src")
    for candidate in candidates:
        if (candidate / "wechat_mcp").is_dir():
            return candidate.resolve()
    return None


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def write_atomic(path: Path, text: str) -> None:
    ensure_private_dir(path.parent)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        stream.write(text)
        temporary = Path(stream.name)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def ensure_schema(state: sqlite3.Connection) -> None:
    state.execute(
        """CREATE TABLE IF NOT EXISTS seen(
            group_id TEXT,
            source TEXT,
            message_id INTEGER,
            sent_at INTEGER,
            kind TEXT,
            excerpt TEXT,
            sender TEXT,
            sender_id TEXT,
            is_self INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            PRIMARY KEY(group_id, source, message_id)
        ) WITHOUT ROWID"""
    )
    columns = {row[1] for row in state.execute("PRAGMA table_info(seen)").fetchall()}
    migrations = {
        "sender": "ALTER TABLE seen ADD COLUMN sender TEXT",
        "sender_id": "ALTER TABLE seen ADD COLUMN sender_id TEXT",
        "is_self": "ALTER TABLE seen ADD COLUMN is_self INTEGER DEFAULT 0",
        "status": "ALTER TABLE seen ADD COLUMN status TEXT DEFAULT 'pending'",
    }
    for col, ddl in migrations.items():
        if col not in columns:
            state.execute(ddl)


def load_projects(root: Path) -> list[dict[str, str]]:
    cfg = root / "projects.json"
    if not cfg.exists():
        return []
    data = json.loads(cfg.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("projects.json 必须是 JSON 数组")
    return [
        {
            "id": str(item["id"]).strip(),
            "group": str(item.get("group") or item["id"]).strip(),
            "project": str(item.get("project") or "未分类项目").strip(),
        }
        for item in data
        if isinstance(item, dict) and item.get("id")
    ]


def save_projects(root: Path, projects: list[dict[str, str]]) -> Path:
    path = root / "projects.json"
    write_atomic(path, json.dumps(projects, ensure_ascii=False, indent=2) + "\n")
    return path


def remove_tracked_group(root: Path, group_id: str) -> dict[str, Any]:
    ensure_private_dir(root)
    projects = load_projects(root)
    kept = [p for p in projects if p["id"] != group_id]
    path = save_projects(root, kept)
    return {"removed": len(projects) - len(kept), "count": len(kept), "config_path": str(path)}


def list_rooms_from_index(index_db: Path, *, days: int | None = None) -> list[dict[str, Any]]:
    """List WeChat room sessions from an im-mcp app.db index (metadata only)."""
    cutoff = int((datetime.now(TZ) - timedelta(days=days)).timestamp()) if days else 0
    with contextlib.closing(open_readonly(index_db)) as chat:
        cols = {r[1] for r in chat.execute("PRAGMA table_info(sessions)").fetchall()}
        has_count = "message_count" in cols
        has_last = "last_time" in cols
        if has_count and has_last:
            rows = chat.execute(
                """
                SELECT s.username,
                       COALESCE(NULLIF(s.display_name, ''), s.username) AS room_name,
                       COALESCE(s.message_count, 0) AS total_msgs,
                       COALESCE(s.last_time, 0) AS last_time
                FROM sessions s
                WHERE s.type = 'room' AND (? = 0 OR COALESCE(s.last_time, 0) >= ?)
                ORDER BY COALESCE(s.last_time, 0) DESC, s.username ASC
                """,
                (cutoff, cutoff),
            ).fetchall()
        else:
            rows = chat.execute(
                """
                SELECT s.username,
                       COALESCE(NULLIF(s.display_name, ''), s.username) AS room_name,
                       COUNT(m.id) AS total_msgs,
                       COALESCE(MAX(m.create_time), 0) AS last_time
                FROM sessions s
                LEFT JOIN messages m ON m.session_username = s.username
                WHERE s.type = 'room'
                GROUP BY s.username
                HAVING ? = 0 OR COALESCE(MAX(m.create_time), 0) >= ?
                ORDER BY last_time DESC, s.username ASC
                """,
                (cutoff, cutoff),
            ).fetchall()
    return [
        {
            "id": str(gid),
            "group": str(name),
            "message_count": int(total or 0),
            "last_time": int(last_time or 0),
            "last_text": format_ts(last_time),
        }
        for gid, name, total, last_time in rows
    ]


def discover_groups(
    root: Path,
    *,
    days: int = 30,
    im_mcp_src: str | Path | None = None,
    keys_file: str | Path | None = None,
    app_db: str | Path | None = None,
    allow_custom_source: bool = False,
) -> dict[str, Any]:
    """Discover all WeChat room sessions via existing app_db or a fresh im-mcp snapshot, and cache rooms.json."""
    ensure_private_dir(root)
    if app_db:
        rooms = list_rooms_from_index(Path(app_db).expanduser().resolve(), days=days if days > 0 else None)
    else:
        src_dir = resolve_im_mcp_src(im_mcp_src, root)
        if not src_dir:
            raise ValueError("未找到 im-mcp 源码目录")
        keys_path = Path(keys_file).expanduser().resolve() if keys_file else (root / "keys.json")
        if not keys_path.is_file():
            raise ValueError("未找到 keys.json")
        keys_data = json.loads(keys_path.read_text(encoding="utf-8"))
        source_db_dir = Path(keys_data["_db_dir"]).expanduser().resolve()
        if not allow_custom_source:
            account_root = (
                Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
            ).resolve()
            if source_db_dir.name != "db_storage" or not source_db_dir.is_relative_to(account_root) or not source_db_dir.is_dir():
                raise ValueError("微信数据目录与本机默认结构不符")
        with tempfile.TemporaryDirectory(prefix="discover-", dir=root) as temp:
            index_path, _, _ = snapshot_via_im_mcp(Path(temp), keys_path, source_db_dir, src_dir)
            rooms = list_rooms_from_index(index_path, days=days if days > 0 else None)
    payload = {"updated_at": int(time.time()), "days": days, "count": len(rooms), "rooms": rooms}
    write_atomic(root / "rooms_cache.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload


def upsert_tracked_group(root: Path, group_id: str, group_name: str, project_name: str) -> dict[str, Any]:
    ensure_private_dir(root)
    projects = load_projects(root)
    updated = False
    for item in projects:
        if item["id"] == group_id:
            item["group"] = group_name
            item["project"] = project_name
            updated = True
            break
    if not updated:
        projects.append({"id": group_id, "group": group_name, "project": project_name})
    path = save_projects(root, projects)
    return {"action": "updated" if updated else "added", "count": len(projects), "config_path": str(path)}


def init_workspace(root: Path, sample_projects: list[dict[str, str]] | None = None) -> dict[str, Any]:
    ensure_private_dir(root)
    cfg = root / "projects.json"
    created = False
    if not cfg.exists():
        defaults = sample_projects or [
            {"id": "10000000001@chatroom", "group": "示例核心执行群", "project": "示例项目 A"},
            {"id": "10000000002@chatroom", "group": "示例交付协同群", "project": "示例项目 B"},
        ]
        save_projects(root, defaults)
        created = True
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
    return {"root": str(root), "projects_created": created, "projects_path": str(cfg)}


def _load_im_mcp_modules(im_mcp_src: Path):
    src_str = str(im_mcp_src.resolve())
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    config = importlib.import_module("wechat_mcp.config")
    database = importlib.import_module("wechat_mcp.database")
    avatars = importlib.import_module("wechat_mcp.adapters.avatars")
    key_tool = importlib.import_module("wechat_mcp.tools.key_tool")
    return config, database, avatars, key_tool


def snapshot_via_im_mcp(
    run_dir: Path,
    keys_file: Path,
    source_db_dir: Path,
    im_mcp_src: Path,
) -> tuple[Path, int, list[str]]:
    """Decrypt WeChat DBs via im-mcp, detect WAL fallbacks, and build a fresh SQLite index."""
    decrypted = run_dir / "decrypted"
    decrypted.mkdir(parents=True, exist_ok=True)
    prev_env = os.environ.get("WECHAT_DECRYPTED_DIR")
    os.environ["WECHAT_DECRYPTED_DIR"] = str(decrypted)
    config, database, avatars, key_tool = _load_im_mcp_modules(im_mcp_src)

    index = run_dir / "app.db"
    old_config_db = getattr(config, "DB_PATH", None)
    old_database_db = getattr(database, "DB_PATH", None)
    old_avatar_dir = getattr(avatars, "USER_WECHAT_DIR", None)
    config.DB_PATH = database.DB_PATH = index
    avatars.USER_WECHAT_DIR = run_dir

    try:
        with (run_dir / "sync.log").open("w", encoding="utf-8") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            logging.basicConfig(stream=log, level=logging.WARNING, force=True)
            result = key_tool.decrypt_all(str(source_db_dir), str(decrypted), str(keys_file))
            if result.get("failed") or not result.get("success"):
                raise ValueError("有数据库刷新失败")
            try:
                etl = database.sync_data(force=True)
            finally:
                database.release_connections()
        warnings = (run_dir / "sync.log").read_text(encoding="utf-8")
        if etl.get("status") != "success" or re.search(r"Error parsing message db|Name2Id 读取失败", warnings):
            raise ValueError("消息索引构建失败")
        wal_warnings = [
            line.rsplit(": ", 1)[-1]
            for line in warnings.splitlines()
            if "合并 WAL 后校验未通过" in line
        ]
        return index, int(result["success"]), wal_warnings
    finally:
        if prev_env is None:
            os.environ.pop("WECHAT_DECRYPTED_DIR", None)
        else:
            os.environ["WECHAT_DECRYPTED_DIR"] = prev_env
        if old_config_db is not None:
            config.DB_PATH = old_config_db
        if old_database_db is not None:
            database.DB_PATH = old_database_db
        if old_avatar_dir is not None:
            avatars.USER_WECHAT_DIR = old_avatar_dir


def _detect_self_username(chat: sqlite3.Connection) -> str | None:
    try:
        row = chat.execute("SELECT value FROM meta WHERE key IN ('self_username', 'account', 'my_username') LIMIT 1").fetchone()
        if row and row[0]:
            return str(row[0])
    except sqlite3.Error:
        pass
    return None


def ingest_from_index(
    state: sqlite3.Connection,
    index_db: Path,
    projects: list[dict[str, str]],
    cutoff: int,
    strict_groups: bool = False,
) -> dict[str, Any]:
    with contextlib.closing(open_readonly(index_db)) as chat:
        if chat.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("索引完整性检查失败")
        self_username = _detect_self_username(chat)
        new_count = 0
        seen_count = 0
        tags: Counter[str] = Counter()
        missing_groups: list[str] = []

        for project in projects:
            group = project["id"]
            exists = chat.execute("SELECT 1 FROM sessions WHERE username=?", (group,)).fetchone()
            if not exists:
                missing_groups.append(project["group"])
                if strict_groups:
                    raise ValueError(f"追踪群不在新索引中: {project['group']}")
                continue

            existing_ids = {
                (row[0], row[1])
                for row in state.execute(
                    "SELECT source, message_id FROM seen WHERE group_id=? AND sent_at>=?",
                    (group, cutoff),
                ).fetchall()
            }
            rows = chat.execute(
                """
                SELECT m.source_file, m.local_id, m.create_time, m.local_type, m.content,
                       m.sender_username,
                       COALESCE(NULLIF(cm.display_name, ''), NULLIF(c.display_name, ''), m.sender_username) AS sender_name
                FROM messages m
                LEFT JOIN chatroom_members cm
                  ON cm.chatroom_username = m.session_username AND cm.member_username = m.sender_username
                LEFT JOIN contacts c
                  ON c.username = m.sender_username
                WHERE m.session_username=? AND m.create_time>=?
                ORDER BY m.create_time, m.source_file, m.local_id
                """,
                (group, cutoff),
            )
            for source_file, message_id, sent_at, kind, body, sender_id, sender_name in rows:
                seen_count += 1
                plain = " ".join(body.split()) if kind == 1 and isinstance(body, str) else ""
                tag = classify(plain)
                if tag:
                    tags[tag] += 1
                is_new = (source_file, message_id) not in existing_ids
                is_self = 1 if (self_username and sender_id == self_username) else 0
                state.execute(
                    """
                    INSERT INTO seen (group_id, source, message_id, sent_at, kind, excerpt, sender, sender_id, is_self, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    ON CONFLICT(group_id, source, message_id) DO UPDATE SET
                        sender = COALESCE(NULLIF(excluded.sender, ''), seen.sender),
                        sender_id = COALESCE(NULLIF(excluded.sender_id, ''), seen.sender_id),
                        is_self = excluded.is_self,
                        kind = excluded.kind,
                        excerpt = excluded.excerpt
                    """,
                    (
                        group,
                        source_file,
                        message_id,
                        sent_at,
                        tag,
                        plain[:360] if tag else None,
                        sender_name or "未标注发言人",
                        sender_id or "",
                        is_self,
                    ),
                )
                if is_new:
                    existing_ids.add((source_file, message_id))
                    new_count += 1

        return {
            "groups": len(projects),
            "missing_groups": missing_groups,
            "messages_seen": seen_count,
            "messages_new": new_count,
            "candidates": dict(tags),
        }


def build_board_payload(
    state: sqlite3.Connection,
    projects: list[dict[str, str]],
    metrics: dict[str, Any],
    cutoff: int,
    window_days: int = 7,
    title: str = "WeChat Sync Kit · 项目信号看板",
) -> dict[str, Any]:
    project_rows: list[dict[str, Any]] = []
    all_items: list[dict[str, Any]] = []
    category_counts: Counter[str] = Counter()
    total_messages = 0
    latest_sent_at = 0

    for project in projects:
        group = project["id"]
        count, newest = state.execute(
            "SELECT count(*), max(sent_at) FROM seen WHERE group_id=? AND sent_at>=?",
            (group, cutoff),
        ).fetchone()
        total_messages += count or 0
        if newest and newest > latest_sent_at:
            latest_sent_at = newest

        rows = state.execute(
            """
            SELECT kind, sent_at, excerpt, source, message_id, sender, sender_id, is_self, status
            FROM seen
            WHERE group_id=? AND sent_at>=? AND kind IS NOT NULL
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 80
            """,
            (group, cutoff),
        ).fetchall()
        project_items = []
        for kind, when, text, source, ident, sender, sender_id, is_self, status in rows:
            category_counts[kind] += 1
            item = {
                "uid": f"{group}:{source}:{ident}",
                "project": project["project"],
                "group": project["group"],
                "group_id": group,
                "kind": kind,
                "sent_at": when,
                "sent_at_text": format_ts(when),
                "sender": sender or "未标注发言人",
                "sender_id": sender_id or "",
                "is_self": bool(is_self),
                "status": status or "pending",
                "excerpt": text or "",
                "source": source,
                "message_id": ident,
            }
            project_items.append(item)
            all_items.append(item)

        project_rows.append(
            {
                "project": project["project"],
                "group": project["group"],
                "group_id": group,
                "message_count": count or 0,
                "candidate_count": len(project_items),
                "latest_at": newest or 0,
                "latest_text": format_ts(newest),
                "items": project_items,
            }
        )

    all_items.sort(key=lambda item: (item["sent_at"], item["message_id"]), reverse=True)
    return {
        "schema_version": "1.0",
        "title": title,
        "window_days": window_days,
        "generated_at": metrics.get("at"),
        "generated_at_text": format_ts(metrics.get("at")),
        "last_usable_at": metrics.get("last_usable_at"),
        "last_usable_text": format_ts(metrics.get("last_usable_at")),
        "health": metrics.get("health", "未知"),
        "warning": metrics.get("warning"),
        "databases": metrics.get("databases", 0),
        "wal_fallbacks": metrics.get("wal_fallbacks", 0),
        "seconds": metrics.get("seconds", 0),
        "messages_new": metrics.get("messages_new", 0),
        "total_messages": total_messages,
        "latest_message_text": format_ts(latest_sent_at),
        "total_candidates": len(all_items),
        "category_counts": dict(category_counts),
        "projects": project_rows,
        "items": all_items,
    }


def write_outputs(root: Path, payload: dict[str, Any]) -> dict[str, str]:
    signals_path = root / "signals.json"
    board_path = root / "board.html"
    write_atomic(signals_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    write_atomic(board_path, render_html_board(payload))
    return {"signals_path": str(signals_path), "board_path": str(board_path)}


def _cache_rooms_safe(root: Path, index_db: Path) -> None:
    try:
        rooms = list_rooms_from_index(index_db, days=None)
        write_atomic(
            root / "rooms_cache.json",
            json.dumps({"updated_at": int(time.time()), "days": 0, "count": len(rooms), "rooms": rooms}, ensure_ascii=False, indent=2) + "\n",
        )
    except (OSError, sqlite3.Error):
        pass


def _merge_all_rooms(
    root: Path,
    index_db: Path,
    existing: list[dict[str, str]],
    days: int,
) -> list[dict[str, str]]:
    existing_map = {p["id"]: p for p in existing}
    rooms = list_rooms_from_index(index_db, days=days if days > 0 else None)
    merged: list[dict[str, str]] = list(existing)
    for room in rooms:
        gid = room["id"]
        if gid in existing_map:
            if room["group"] and room["group"] != gid:
                existing_map[gid]["group"] = room["group"]
        else:
            entry = {"id": gid, "group": room["group"], "project": "全部微信群"}
            merged.append(entry)
            existing_map[gid] = entry
    save_projects(root, merged)
    return merged


def refresh_workspace(
    root: Path,
    *,
    days: int = 7,
    im_mcp_src: str | Path | None = None,
    keys_file: str | Path | None = None,
    app_db: str | Path | None = None,
    allow_custom_source: bool = False,
    track_all: bool = False,
) -> dict[str, Any]:
    """Run an atomic sync cycle: im-mcp decrypt/ETL (or existing app_db) -> project.db -> signals.json + board.html."""
    os.umask(0o077)
    ensure_private_dir(root)
    status_path = root / "status.json"
    projects = load_projects(root)
    if not projects and not track_all:
        raise ValueError("追踪群列表为空，请先运行 init-config 或编辑 projects.json")

    with (root / "refresh.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"health": "已有同步运行", "exit_code": 0}

        cutoff = int((datetime.now(TZ) - timedelta(days=days)).timestamp())
        started = time.monotonic()
        now = int(time.time())
        previous = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}

        with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
            ensure_schema(state)
            try:
                if app_db:
                    index_path = Path(app_db).expanduser().resolve()
                    if not index_path.is_file():
                        raise ValueError("指定的索引数据库不存在")
                    if track_all:
                        projects = _merge_all_rooms(root, index_path, projects, days)
                    _cache_rooms_safe(root, index_path)
                    with state:
                        ingested = ingest_from_index(state, index_path, projects, cutoff, strict_groups=False)
                    metrics: dict[str, Any] = {
                        "health": "可用",
                        "warning": (
                            "部分配置群未出现在索引中: " + "、".join(ingested["missing_groups"])
                            if ingested["missing_groups"]
                            else None
                        ),
                        "databases": 1,
                        "wal_fallbacks": 0,
                        "mode": "app_db",
                        **ingested,
                    }
                else:
                    src_dir = resolve_im_mcp_src(im_mcp_src, root)
                    if not src_dir:
                        raise ValueError("未找到 im-mcp 源码目录，请通过 --im-mcp-src 或 WECHAT_IM_MCP_SRC 指定")
                    keys_path = Path(keys_file).expanduser().resolve() if keys_file else (root / "keys.json")
                    if not keys_path.is_file():
                        raise ValueError("未找到 keys.json，请先通过 im-mcp 完成本机授权密钥配置")
                    keys_data = json.loads(keys_path.read_text(encoding="utf-8"))
                    source_db_dir = Path(keys_data["_db_dir"]).expanduser().resolve()
                    if not allow_custom_source:
                        account_root = (
                            Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
                        ).resolve()
                        if source_db_dir.name != "db_storage" or not source_db_dir.is_relative_to(account_root) or not source_db_dir.is_dir():
                            raise ValueError("微信数据目录与本机默认结构不符（如需自定义请传入 allow_custom_source）")
                    with tempfile.TemporaryDirectory(prefix="run-", dir=root) as temp:
                        index_path, databases, wal = snapshot_via_im_mcp(Path(temp), keys_path, source_db_dir, src_dir)
                        if track_all:
                            projects = _merge_all_rooms(root, index_path, projects, days)
                        _cache_rooms_safe(root, index_path)
                        with state:
                            ingested = ingest_from_index(state, index_path, projects, cutoff, strict_groups=False)
                    warn_parts = []
                    if wal:
                        warn_parts.append("部分数据库按主库快照读取，近期消息可能延迟。回退库：" + "、".join(wal))
                    if ingested["missing_groups"]:
                        warn_parts.append("未命中群：" + "、".join(ingested["missing_groups"]))
                    metrics = {
                        "health": "部分 WAL 回退" if wal else "可用",
                        "warning": "；".join(warn_parts) if warn_parts else None,
                        "databases": databases,
                        "wal_fallbacks": len(wal),
                        "mode": "im_mcp",
                        **ingested,
                    }
                metrics["last_usable_at"] = now
                exit_code = 0
            except (ValueError, OSError, sqlite3.Error, RuntimeError, KeyError, json.JSONDecodeError) as exc:
                metrics = {
                    "health": "刷新失败",
                    "last_usable_at": previous.get("last_usable_at"),
                    "warning": str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                    "databases": 0,
                    "wal_fallbacks": 0,
                }
                exit_code = 1

            metrics.update(at=now, seconds=round(time.monotonic() - started, 1), window_days=days)
            payload = build_board_payload(state, projects, metrics, cutoff, window_days=days)
            outputs = write_outputs(root, payload)
            metrics.update(outputs)
            write_atomic(status_path, json.dumps(metrics, ensure_ascii=False, indent=2) + "\n")
            metrics["exit_code"] = exit_code
            return metrics


def get_status(root: Path) -> dict[str, Any]:
    status_path = root / "status.json"
    projects = load_projects(root)
    if status_path.exists():
        data = json.loads(status_path.read_text(encoding="utf-8"))
    else:
        data = {"health": "尚未刷新", "warning": None}
    data["root"] = str(root)
    data["tracked_groups"] = len(projects)
    data["has_project_db"] = (root / "project.db").exists()
    data["has_signals_json"] = (root / "signals.json").exists()
    data["has_board_html"] = (root / "board.html").exists()
    data["im_mcp_src"] = str(resolve_im_mcp_src(root=root) or "")
    return data


def query_signals(
    root: Path,
    *,
    days: int = 7,
    project: str | None = None,
    group_id: str | None = None,
    kind: str | None = None,
    sender: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    db_path = root / "project.db"
    if not db_path.exists():
        return {"total": 0, "items": [], "note": "project.db 尚未初始化，请先运行 refresh 或 demo"}
    projects = load_projects(root)
    group_map = {p["id"]: p for p in projects}
    cutoff = int((datetime.now(TZ) - timedelta(days=days)).timestamp())

    with contextlib.closing(sqlite3.connect(db_path)) as state:
        ensure_schema(state)
        rows = state.execute(
            """
            SELECT group_id, source, message_id, sent_at, kind, excerpt, sender, sender_id, is_self, status
            FROM seen
            WHERE sent_at >= ? AND kind IS NOT NULL
            ORDER BY sent_at DESC, message_id DESC
            """,
            (cutoff,),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for gid, source, mid, sent_at, row_kind, excerpt, sender_name, sender_id, is_self, row_status in rows:
        meta = group_map.get(gid, {"project": "未分类项目", "group": gid})
        if project and meta["project"] != project:
            continue
        if group_id and gid != group_id:
            continue
        if kind and row_kind != kind:
            continue
        if sender and sender.lower() not in (sender_name or "").lower():
            continue
        current_status = row_status or "pending"
        if status and current_status != status:
            continue
        items.append(
            {
                "uid": f"{gid}:{source}:{mid}",
                "project": meta["project"],
                "group": meta["group"],
                "group_id": gid,
                "kind": row_kind,
                "sent_at": sent_at,
                "sent_at_text": format_ts(sent_at),
                "sender": sender_name or "未标注发言人",
                "sender_id": sender_id or "",
                "is_self": bool(is_self),
                "status": current_status,
                "excerpt": excerpt or "",
                "source": source,
                "message_id": mid,
            }
        )
    return {"total": len(items), "items": items[: max(1, min(limit, 200))]}


def update_signal_status(root: Path, uid: str, new_status: str) -> dict[str, Any]:
    if new_status not in ("pending", "reviewed", "dismissed"):
        raise ValueError("status 必须为 pending / reviewed / dismissed")
    parts = uid.split(":")
    if len(parts) != 3:
        raise ValueError("uid 格式无效，应为 group_id:source:message_id")
    gid, source, mid_raw = parts
    mid = int(mid_raw)
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        with state:
            cur = state.execute(
                "UPDATE seen SET status=? WHERE group_id=? AND source=? AND message_id=?",
                (new_status, gid, source, mid),
            )
    return {"uid": uid, "status": new_status, "updated": cur.rowcount}


def generate_demo(root: Path) -> dict[str, Any]:
    """Populate synthetic, privacy-free sample data and render signals.json + board.html."""
    ensure_private_dir(root)
    now = int(time.time())
    demo_projects = [
        {"id": "10000000001@chatroom", "group": "Q4 增长投放执行群", "project": "Q4 增长与投放"},
        {"id": "10000000002@chatroom", "group": "素材设计与审稿群", "project": "Q4 增长与投放"},
        {"id": "10000000003@chatroom", "group": "华东客户交付验收群", "project": "华东客户交付"},
    ]
    save_projects(root, demo_projects)
    sample_rows = [
        ("10000000001@chatroom", "message_0.db", 101, now - 3600, "投放素材审核卡住了，渠道接口暂时无法回传数据，需研发排查。", "林产品", "demo_u1", 0),
        ("10000000001@chatroom", "message_0.db", 102, now - 7200, "请运营同学今天 18:00 前完成投放预算表核对并提交。", "陈运营", "demo_u2", 0),
        ("10000000002@chatroom", "message_0.db", 201, now - 14400, "主视觉定稿最晚周四中午提交，方便周五灰度上线。", "周设计", "demo_u3", 0),
        ("10000000003@chatroom", "message_0.db", 301, now - 21600, "客户初验已通过，下周二 10:00 正式开始终验答辩。", "赵交付", "demo_u4", 0),
        ("10000000003@chatroom", "message_0.db", 302, now - 28800, "我会把部署手册和验收单一起发给客户接口人。", "张工程", "demo_u5", 1),
    ]
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        with state:
            for gid, src, mid, ts, text, sender, sid, is_self in sample_rows:
                kind = classify(text)
                state.execute(
                    """
                    INSERT INTO seen (group_id, source, message_id, sent_at, kind, excerpt, sender, sender_id, is_self, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    ON CONFLICT(group_id, source, message_id) DO UPDATE SET
                        kind=excluded.kind, excerpt=excluded.excerpt, sender=excluded.sender
                    """,
                    (gid, src, mid, ts, kind, text, sender, sid, is_self),
                )
        cutoff = int((datetime.now(TZ) - timedelta(days=7)).timestamp())
        metrics = {
            "health": "演示数据",
            "warning": "当前为脱敏演示数据；接入本机 im-mcp 与 keys.json 后可切换真实同步。",
            "databases": 1,
            "wal_fallbacks": 0,
            "messages_new": len(sample_rows),
            "at": now,
            "last_usable_at": now,
            "seconds": 0.1,
            "window_days": 7,
        }
        payload = build_board_payload(state, demo_projects, metrics, cutoff, window_days=7, title="WeChat Sync Kit · 演示看板")
        outputs = write_outputs(root, payload)
        metrics.update(outputs)
        write_atomic(root / "status.json", json.dumps(metrics, ensure_ascii=False, indent=2) + "\n")
        return metrics
