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
URL_RE = re.compile(r"https?://\S+")
XML_TAG_RE = re.compile(r"<[^>]+>|<!\[CDATA\[|\]\]>|&[a-zA-Z]+;")
EMOJI_BRACKET_RE = re.compile(r"\[[^\]]{1,12}\]")
SYSMSG_NOISE_RE = re.compile(r"撤回了一条消息|拍了拍|加入了群聊|修改群名为|邀请.*加入了群聊|<sysmsg|<msg>|sysmsgtemplate", re.IGNORECASE)
TOPIC_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#.-]{2,20}|[\u4e00-\u9fff]{2,6}")
TOPIC_STOPWORDS = {
    "大家", "各位", "收到", "好的", "可以", "一下", "我们", "你们", "他们", "这个", "那个", "已经",
    "现在", "今天", "明天", "昨天", "时间", "问题", "如果", "需要", "欢迎", "谢谢", "感谢", "老师",
    "同学", "还有", "没有", "就是", "不是", "一个", "一起", "一下", "可以", "可能", "应该", "这样",
    "怎么", "什么", "哪里", "看看", "知道", "觉得", "希望", "还是", "或者", "以及", "关于", "相关",
    "进行", "开始", "完成", "直接", "通过", "查看", "点击", "进入", "消息", "图片", "表情", "语音",
    "链接", "文件", "视频", "引用", "撤回", "所有人", "请问", "麻烦", "哈哈", "哈哈哈", "不错",
    "支持", "关注", "参加", "参与", "活动", "群里", "微信", "朋友", "各位同学", "大家好",
    "撤回了一条消", "一条消息", "捂脸", "破涕为笑", "机智", "偷笑", "好的好的", "谢谢老师",
    "chatroom", "sysmsg", "sysmsgtemplate", "cdata", "type", "content", "template", "link",
    "username", "nickname", "member", "memberlist", "plain", "text", "xml", "msg", "appmsg",
    "delchatroommember", "revokemsg", "newmsgid", "replacemsg", "session", "title", "url",
}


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
            mentions_me INTEGER DEFAULT 0,
            body TEXT,
            status TEXT DEFAULT 'pending',
            PRIMARY KEY(group_id, source, message_id)
        ) WITHOUT ROWID"""
    )
    columns = {row[1] for row in state.execute("PRAGMA table_info(seen)").fetchall()}
    migrations = {
        "sender": "ALTER TABLE seen ADD COLUMN sender TEXT",
        "sender_id": "ALTER TABLE seen ADD COLUMN sender_id TEXT",
        "is_self": "ALTER TABLE seen ADD COLUMN is_self INTEGER DEFAULT 0",
        "mentions_me": "ALTER TABLE seen ADD COLUMN mentions_me INTEGER DEFAULT 0",
        "body": "ALTER TABLE seen ADD COLUMN body TEXT",
        "status": "ALTER TABLE seen ADD COLUMN status TEXT DEFAULT 'pending'",
    }
    for col, ddl in migrations.items():
        if col not in columns:
            state.execute(ddl)
    state.execute(
        """CREATE TABLE IF NOT EXISTS group_digests(
            group_id TEXT PRIMARY KEY,
            discussion_summary TEXT DEFAULT '',
            key_points_json TEXT DEFAULT '[]',
            relevance_note TEXT DEFAULT '',
            my_next_step TEXT DEFAULT '',
            source TEXT DEFAULT 'agent',
            updated_at INTEGER DEFAULT 0
        )"""
    )
    state.execute(
        """CREATE TABLE IF NOT EXISTS tracked_events(
            event_id TEXT PRIMARY KEY,
            group_id TEXT NOT NULL,
            project TEXT DEFAULT '',
            title TEXT NOT NULL,
            category TEXT DEFAULT '进展追踪',
            status TEXT DEFAULT 'tracking',
            priority TEXT DEFAULT 'medium',
            relevance TEXT DEFAULT '中相关',
            owner TEXT DEFAULT '',
            due_text TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            next_action TEXT DEFAULT '',
            timeline_json TEXT DEFAULT '[]',
            source TEXT DEFAULT 'agent',
            created_at INTEGER DEFAULT 0,
            updated_at INTEGER DEFAULT 0
        )"""
    )


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _auto_digest_for_group(
    group_name: str,
    window_days: int,
    msg_count: int,
    active_senders: int,
    self_count: int,
    mention_count: int,
    topics: list[str],
    recent_rows: list[tuple[Any, ...]],
    project_items: list[dict[str, Any]],
) -> dict[str, Any]:
    if msg_count == 0:
        return {
            "discussion_summary": f"最近 {window_days} 天暂无新消息。",
            "key_points": [],
            "relevance_note": "窗口期内没有新的讨论或需要关注的变化。",
            "my_next_step": "暂无动作。",
            "source": "auto",
            "updated_at": 0,
        }
    # Group substantive messages by day to form readable bullet points
    key_points: list[str] = []
    seen_prefixes: set[str] = set()
    for r in recent_rows:
        txt = str(r[4] or "").strip()
        if len(txt) < 12:
            continue
        prefix = txt[:18]
        if prefix in seen_prefixes:
            continue
        seen_prefixes.add(prefix)
        ts = datetime.fromtimestamp(r[0], TZ).strftime("%m-%d")
        who = r[1] or "群友"
        key_points.append(f"{ts} {who}：{txt[:72]}{'…' if len(txt) > 72 else ''}")
        if len(key_points) >= 3:
            break
    parts = [f"近 {window_days} 天共 {msg_count} 条消息（{active_senders} 人参与）"]
    if topics:
        parts.append("主要围绕「" + " / ".join(topics[:3]) + "」展开")
    if project_items:
        parts.append(f"产生 {len(project_items)} 条待复核关键事项")
    rel_bits = []
    if self_count:
        rel_bits.append(f"你主动参与发言 {self_count} 次")
    if mention_count:
        rel_bits.append(f"被 @/全体提醒 {mention_count} 次")
    if not rel_bits:
        rel_bits.append("你近期未直接发言，以旁观或信息同步为主")
    return {
        "discussion_summary": "，".join(parts) + "。",
        "key_points": key_points,
        "relevance_note": "，".join(rel_bits) + "。",
        "my_next_step": "查看待复核事项并确认是否需要跟进。" if (project_items or mention_count) else "保持关注即可。",
        "source": "auto",
        "updated_at": 0,
    }


def upsert_group_digest(
    root: Path,
    group_id: str,
    *,
    discussion_summary: str,
    key_points: list[str] | None = None,
    relevance_note: str = "",
    my_next_step: str = "",
    source: str = "agent",
) -> dict[str, Any]:
    ensure_private_dir(root)
    now = int(time.time())
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        with state:
            state.execute(
                """
                INSERT INTO group_digests (group_id, discussion_summary, key_points_json, relevance_note, my_next_step, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    discussion_summary = excluded.discussion_summary,
                    key_points_json = excluded.key_points_json,
                    relevance_note = excluded.relevance_note,
                    my_next_step = excluded.my_next_step,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    discussion_summary.strip(),
                    json.dumps(key_points or [], ensure_ascii=False),
                    relevance_note.strip(),
                    my_next_step.strip(),
                    source,
                    now,
                ),
            )
    return {"ok": True, "group_id": group_id, "updated_at": now}


def upsert_tracked_event(
    root: Path,
    *,
    event_id: str,
    group_id: str,
    project: str = "",
    title: str,
    category: str = "进展追踪",
    status: str = "tracking",
    priority: str = "medium",
    relevance: str = "中相关",
    owner: str = "",
    due_text: str = "",
    summary: str = "",
    next_action: str = "",
    timeline: list[dict[str, str]] | None = None,
    source: str = "agent",
) -> dict[str, Any]:
    if status not in ("action_needed", "tracking", "waiting", "resolved", "ignored"):
        raise ValueError("status 必须是 action_needed / tracking / waiting / resolved / ignored")
    if priority not in ("urgent", "high", "medium", "low"):
        priority = "medium"
    ensure_private_dir(root)
    now = int(time.time())
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        with state:
            state.execute(
                """
                INSERT INTO tracked_events (
                    event_id, group_id, project, title, category, status, priority, relevance,
                    owner, due_text, summary, next_action, timeline_json, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    group_id = excluded.group_id,
                    project = COALESCE(NULLIF(excluded.project, ''), tracked_events.project),
                    title = excluded.title,
                    category = excluded.category,
                    status = excluded.status,
                    priority = excluded.priority,
                    relevance = excluded.relevance,
                    owner = excluded.owner,
                    due_text = excluded.due_text,
                    summary = excluded.summary,
                    next_action = excluded.next_action,
                    timeline_json = excluded.timeline_json,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    event_id,
                    group_id,
                    project.strip(),
                    title.strip(),
                    category.strip() or "进展追踪",
                    status,
                    priority,
                    relevance.strip() or "中相关",
                    owner.strip(),
                    due_text.strip(),
                    summary.strip(),
                    next_action.strip(),
                    json.dumps(timeline or [], ensure_ascii=False),
                    source,
                    now,
                    now,
                ),
            )
    return {"ok": True, "event_id": event_id, "updated_at": now}


def update_tracked_event_status(
    root: Path,
    event_id: str,
    *,
    status: str | None = None,
    next_action: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    if status and status not in ("action_needed", "tracking", "waiting", "resolved", "ignored"):
        raise ValueError("status 必须是 action_needed / tracking / waiting / resolved / ignored")
    now = int(time.time())
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        row = state.execute(
            "SELECT status, next_action, timeline_json FROM tracked_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if not row:
            raise KeyError(f"事件不存在: {event_id}")
        new_status = status or row[0]
        new_action = next_action if next_action is not None else row[1]
        tl = _parse_json_list(row[2])
        if note and note.strip():
            tl.append({"time": datetime.fromtimestamp(now, TZ).strftime("%m-%d %H:%M"), "text": f"[跟进] {note.strip()}"})
        with state:
            state.execute(
                "UPDATE tracked_events SET status=?, next_action=?, timeline_json=?, updated_at=? WHERE event_id=?",
                (new_status, new_action, json.dumps(tl, ensure_ascii=False), now, event_id),
            )
    return {"ok": True, "event_id": event_id, "status": new_status, "updated_at": now}


def rebuild_outputs_from_db(root: Path, days: int | None = None) -> dict[str, Any]:
    """Rebuild signals.json and board.html from current project.db (including saved digests & tracked events)."""
    status_path = root / "status.json"
    metrics = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    window_days = int(days or metrics.get("window_days") or 7)
    cutoff = int((datetime.now(TZ) - timedelta(days=window_days)).timestamp())
    projects = load_projects(root)
    with contextlib.closing(sqlite3.connect(root / "project.db")) as state:
        ensure_schema(state)
        payload = build_board_payload(state, projects, metrics, cutoff, window_days=window_days)
    outputs = write_outputs(root, payload)
    return {"ok": True, "events": len(payload.get("events", [])), "projects": len(payload.get("projects", [])), **outputs}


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


def _detect_self_username(
    chat: sqlite3.Connection,
    source_db_dir: Path | None = None,
    explicit_self: str | None = None,
) -> str | None:
    if explicit_self and explicit_self.strip():
        return explicit_self.strip()
    try:
        row = chat.execute("SELECT value FROM meta WHERE key IN ('self_username', 'account', 'my_username') LIMIT 1").fetchone()
        if row and row[0]:
            return str(row[0])
    except sqlite3.Error:
        pass
    if source_db_dir is not None:
        # macOS WeChat 4 path: .../xwechat_files/<account_id>_<4hex>/db_storage
        acct = source_db_dir.parent.name
        if acct:
            if acct.startswith("wxid_") and acct.count("_") >= 2:
                return acct.rsplit("_", 1)[0]
            return re.sub(r"_[0-9a-fA-F]{4}$", "", acct)
    return None


def _collect_self_aliases(chat: sqlite3.Connection, self_username: str | None) -> set[str]:
    aliases: set[str] = set()
    if not self_username:
        return aliases
    try:
        row = chat.execute("SELECT display_name, alias FROM contacts WHERE username=? LIMIT 1", (self_username,)).fetchone()
        if row:
            for val in row:
                if val and len(str(val).strip()) >= 2:
                    aliases.add(str(val).strip())
    except sqlite3.Error:
        pass
    try:
        for (name,) in chat.execute(
            "SELECT DISTINCT display_name FROM chatroom_members WHERE member_username=? AND display_name IS NOT NULL",
            (self_username,),
        ).fetchall():
            cleaned = str(name).strip()
            if len(cleaned) >= 2:
                aliases.add(cleaned)
    except sqlite3.Error:
        pass
    return aliases


def _mentions_me(text: str, self_aliases: set[str], is_self: bool) -> int:
    if not text or is_self:
        return 0
    if "@所有人" in text or "@All" in text or "@all" in text:
        return 1
    for alias in self_aliases:
        if f"@{alias}" in text or f"＠{alias}" in text:
            return 1
    return 0


def _clean_preview(text: str, limit: int = 200) -> str:
    if not text:
        return ""
    if "<sysmsg" in text or "<msg>" in text or "sysmsgtemplate" in text:
        return ""
    cleaned = " ".join(text.split())
    # Strip leading `<wxid>: ` if any adapter left it
    cleaned = re.sub(r"^(?:wxid_[a-zA-Z0-9_-]+|[a-zA-Z0-9_-]{6,32}):\s*", "", cleaned)
    if SYSMSG_NOISE_RE.search(cleaned):
        return ""
    return cleaned[:limit]


def _extract_topics(texts: list[str], top_k: int = 5) -> list[str]:
    counts: Counter[str] = Counter()
    for raw in texts:
        if not raw or raw.startswith("[") or SYSMSG_NOISE_RE.search(raw):
            continue
        body = XML_TAG_RE.sub(" ", raw)
        body = EMOJI_BRACKET_RE.sub(" ", body)
        body = URL_RE.sub(" ", body)
        seen_in_msg: set[str] = set()
        for tok in TOPIC_TOKEN_RE.findall(body):
            norm = tok.strip("._-+#")
            if len(norm) < 2 or norm.isdigit():
                continue
            low = norm.lower()
            if low in TOPIC_STOPWORDS or norm in TOPIC_STOPWORDS:
                continue
            if low in ("http", "https", "www", "com", "cn", "html", "pdf", "png", "jpg", "wxid"):
                continue
            if norm not in seen_in_msg:
                counts[norm] += 1
                seen_in_msg.add(norm)
    return [w for w, c in counts.most_common(top_k) if c >= 2 or len(texts) <= 6]


def _compute_relevance(
    *,
    self_count: int,
    mention_count: int,
    candidate_count: int,
    message_count: int,
    latest_at: int,
    now: int,
) -> dict[str, Any]:
    score = 0
    reasons: list[str] = []
    if self_count > 0:
        pts = min(45, 22 + self_count * 7)
        score += pts
        reasons.append(f"我发言 {self_count} 次")
    if mention_count > 0:
        pts = min(30, 15 + mention_count * 6)
        score += pts
        reasons.append(f"@我/全体 {mention_count} 次")
    if candidate_count > 0:
        pts = min(22, 8 + candidate_count * 3)
        score += pts
        reasons.append(f"待复核事项 {candidate_count} 条")
    if message_count > 0 and latest_at:
        age_hours = max(0.0, (now - latest_at) / 3600.0)
        if age_hours <= 24:
            score += 10
            reasons.append("24h 内活跃")
        elif age_hours <= 72:
            score += 5
            reasons.append("近 3 天活跃")
    if message_count >= 50:
        score += 5
    score = min(100, score)
    if score >= 55 or self_count >= 2 or mention_count >= 2:
        level = "高相关"
        tier = "high"
    elif score >= 25 or self_count >= 1 or mention_count >= 1 or candidate_count >= 1:
        level = "中相关"
        tier = "medium"
    else:
        level = "低相关"
        tier = "low"
    if not reasons:
        reasons.append("近期无直接互动" if message_count > 0 else "窗口期无新消息")
    return {"score": score, "level": level, "tier": tier, "reasons": reasons}


def ingest_from_index(
    state: sqlite3.Connection,
    index_db: Path,
    projects: list[dict[str, str]],
    cutoff: int,
    strict_groups: bool = False,
    source_db_dir: Path | None = None,
    explicit_self: str | None = None,
) -> dict[str, Any]:
    with contextlib.closing(open_readonly(index_db)) as chat:
        if chat.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("索引完整性检查失败")
        self_username = _detect_self_username(chat, source_db_dir=source_db_dir, explicit_self=explicit_self)
        self_aliases = _collect_self_aliases(chat, self_username)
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
                preview = _clean_preview(body if (kind == 1 and isinstance(body, str)) else "", limit=240)
                tag = classify(plain)
                if tag:
                    tags[tag] += 1
                is_new = (source_file, message_id) not in existing_ids
                is_self = 1 if (self_username and sender_id == self_username) else 0
                mentions_me = _mentions_me(plain, self_aliases, bool(is_self))
                state.execute(
                    """
                    INSERT INTO seen (group_id, source, message_id, sent_at, kind, excerpt, sender, sender_id, is_self, mentions_me, body, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                    ON CONFLICT(group_id, source, message_id) DO UPDATE SET
                        sender = COALESCE(NULLIF(excluded.sender, ''), seen.sender),
                        sender_id = COALESCE(NULLIF(excluded.sender_id, ''), seen.sender_id),
                        is_self = excluded.is_self,
                        mentions_me = excluded.mentions_me,
                        body = excluded.body,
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
                        mentions_me,
                        preview,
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
            "self_username": self_username or "",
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
    all_interactions: list[dict[str, Any]] = []
    category_counts: Counter[str] = Counter()
    total_messages = 0
    total_self_messages = 0
    total_mentions_me = 0
    latest_sent_at = 0
    now = int(time.time())
    seen_cols = {r[1] for r in state.execute("PRAGMA table_info(seen)").fetchall()}
    has_body = "body" in seen_cols
    has_mentions = "mentions_me" in seen_cols
    group_meta_map = {p["id"]: p for p in projects}
    saved_digests: dict[str, dict[str, Any]] = {}
    try:
        for gid, dsum, kp_json, rnote, nstep, dsrc, uat in state.execute(
            "SELECT group_id, discussion_summary, key_points_json, relevance_note, my_next_step, source, updated_at FROM group_digests"
        ).fetchall():
            saved_digests[gid] = {
                "discussion_summary": dsum or "",
                "key_points": _parse_json_list(kp_json),
                "relevance_note": rnote or "",
                "my_next_step": nstep or "",
                "source": dsrc or "agent",
                "updated_at": uat or 0,
                "updated_at_text": format_ts(uat) if uat else "",
            }
    except sqlite3.Error:
        pass

    tracked_events: list[dict[str, Any]] = []
    events_by_group: dict[str, list[dict[str, Any]]] = {}
    try:
        for row in state.execute(
            """
            SELECT event_id, group_id, project, title, category, status, priority, relevance,
                   owner, due_text, summary, next_action, timeline_json, source, created_at, updated_at
            FROM tracked_events
            ORDER BY
                CASE status WHEN 'action_needed' THEN 0 WHEN 'tracking' THEN 1 WHEN 'waiting' THEN 2 WHEN 'resolved' THEN 3 ELSE 4 END,
                CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                updated_at DESC
            """
        ).fetchall():
            gid = row[1]
            meta = group_meta_map.get(gid, {"project": row[2] or "微信项目", "group": gid})
            ev = {
                "event_id": row[0],
                "group_id": gid,
                "group": meta.get("group", gid),
                "project": row[2] or meta.get("project", "微信项目"),
                "title": row[3],
                "category": row[4] or "进展追踪",
                "status": row[5] or "tracking",
                "priority": row[6] or "medium",
                "relevance": row[7] or "中相关",
                "owner": row[8] or "",
                "due_text": row[9] or "",
                "summary": row[10] or "",
                "next_action": row[11] or "",
                "timeline": _parse_json_list(row[12]),
                "source": row[13] or "agent",
                "created_at": row[14] or 0,
                "updated_at": row[15] or 0,
                "updated_at_text": format_ts(row[15]) if row[15] else "",
            }
            tracked_events.append(ev)
            events_by_group.setdefault(gid, []).append(ev)
    except sqlite3.Error:
        pass

    for project in projects:
        group = project["id"]
        count, newest = state.execute(
            "SELECT count(*), max(sent_at) FROM seen WHERE group_id=? AND sent_at>=?",
            (group, cutoff),
        ).fetchone()
        total_messages += count or 0
        if newest and newest > latest_sent_at:
            latest_sent_at = newest

        self_count, mention_count, active_senders = state.execute(
            f"""
            SELECT COALESCE(SUM(CASE WHEN is_self=1 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN {('mentions_me=1' if has_mentions else '0')} THEN 1 ELSE 0 END), 0),
                   COUNT(DISTINCT NULLIF(sender_id, ''))
            FROM seen
            WHERE group_id=? AND sent_at>=?
            """,
            (group, cutoff),
        ).fetchone()
        self_count = int(self_count or 0)
        mention_count = int(mention_count or 0)
        active_senders = int(active_senders or 0)
        total_self_messages += self_count
        total_mentions_me += mention_count

        top_speakers = [
            {"sender": s or "未标注发言人", "count": int(c), "is_self": bool(is_s)}
            for s, c, is_s in state.execute(
                """
                SELECT COALESCE(NULLIF(sender, ''), '未标注发言人'), COUNT(*) AS cnt, MAX(is_self)
                FROM seen
                WHERE group_id=? AND sent_at>=? AND COALESCE(sender_id, '') != ?
                GROUP BY COALESCE(NULLIF(sender, ''), '未标注发言人')
                ORDER BY cnt DESC
                LIMIT 4
                """,
                (group, cutoff, group),
            ).fetchall()
        ]

        body_expr = "COALESCE(NULLIF(body, ''), excerpt, '')" if has_body else "COALESCE(excerpt, '')"
        mention_expr = "mentions_me" if has_mentions else "0"
        recent_rows = state.execute(
            f"""
            SELECT sent_at, sender, is_self, {mention_expr}, {body_expr}, kind
            FROM seen
            WHERE group_id=? AND sent_at>=? AND length(trim({body_expr})) > 0
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 40
            """,
            (group, cutoff),
        ).fetchall()
        topics = _extract_topics([r[4] for r in recent_rows if r[4]], top_k=5)
        recent_messages = [
            {
                "sent_at": r[0],
                "sent_at_text": format_ts(r[0]),
                "sender": r[1] or "未标注发言人",
                "is_self": bool(r[2]),
                "mentions_me": bool(r[3]),
                "text": (r[4] or "")[:160],
                "kind": r[5],
            }
            for r in recent_rows[:5]
        ]
        my_rows = state.execute(
            f"""
            SELECT sent_at, sender, is_self, {mention_expr}, {body_expr}, kind, source, message_id
            FROM seen
            WHERE group_id=? AND sent_at>=? AND (is_self=1 OR {mention_expr}=1)
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 12
            """,
            (group, cutoff),
        ).fetchall()
        my_interactions = []
        for r in my_rows:
            entry = {
                "project": project["project"],
                "group": project["group"],
                "group_id": group,
                "sent_at": r[0],
                "sent_at_text": format_ts(r[0]),
                "sender": r[1] or "未标注发言人",
                "is_self": bool(r[2]),
                "mentions_me": bool(r[3]),
                "role": "我发送" if r[2] else "@我/全体",
                "text": (r[4] or "")[:200] or "[非文本或无预览]",
                "kind": r[5],
                "source": r[6],
                "message_id": r[7],
            }
            my_interactions.append(entry)
            all_interactions.append(entry)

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

        relevance = _compute_relevance(
            self_count=self_count,
            mention_count=mention_count,
            candidate_count=len(project_items),
            message_count=int(count or 0),
            latest_at=int(newest or 0),
            now=now,
        )
        digest = saved_digests.get(group) or _auto_digest_for_group(
            project["group"],
            window_days,
            int(count or 0),
            active_senders,
            self_count,
            mention_count,
            topics,
            recent_rows,
            project_items,
        )
        summary_text = digest["discussion_summary"]

        project_rows.append(
            {
                "project": project["project"],
                "group": project["group"],
                "group_id": group,
                "message_count": count or 0,
                "candidate_count": len(project_items),
                "active_senders": active_senders,
                "self_message_count": self_count,
                "mentions_me_count": mention_count,
                "relevance": relevance,
                "topics": topics,
                "summary": summary_text,
                "digest": digest,
                "events": events_by_group.get(group, []),
                "top_speakers": top_speakers,
                "recent_messages": recent_messages,
                "my_interactions": my_interactions,
                "latest_at": newest or 0,
                "latest_text": format_ts(newest),
                "items": project_items,
            }
        )

    all_items.sort(key=lambda item: (item["sent_at"], item["message_id"]), reverse=True)
    all_interactions.sort(key=lambda item: (item["sent_at"], item["message_id"]), reverse=True)
    high_relevance_groups = sum(1 for r in project_rows if r["relevance"]["tier"] == "high")
    my_active_groups = sum(1 for r in project_rows if r["self_message_count"] > 0 or r["mentions_me_count"] > 0)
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
        "self_message_count": total_self_messages,
        "mentions_me_count": total_mentions_me,
        "high_relevance_groups": high_relevance_groups,
        "my_active_groups": my_active_groups,
        "latest_message_text": format_ts(latest_sent_at),
        "total_candidates": len(all_items),
        "category_counts": dict(category_counts),
        "projects": project_rows,
        "events": tracked_events,
        "my_interactions": all_interactions[:60],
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
                            ingested = ingest_from_index(
                                state,
                                index_path,
                                projects,
                                cutoff,
                                strict_groups=False,
                                source_db_dir=source_db_dir,
                            )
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
