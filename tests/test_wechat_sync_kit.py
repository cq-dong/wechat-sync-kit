"""Unit and integration tests for wechat-sync-kit (synthetic data only)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from wechat_sync_kit import cli, tracker  # noqa: E402


def build_synthetic_app_db(path: Path, now: int) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE sessions (username TEXT PRIMARY KEY, type TEXT, display_name TEXT);
        CREATE TABLE contacts (username TEXT PRIMARY KEY, alias TEXT, display_name TEXT, type INTEGER);
        CREATE TABLE chatroom_members (chatroom_username TEXT, member_username TEXT, display_name TEXT, PRIMARY KEY(chatroom_username, member_username));
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT, local_id INTEGER, session_username TEXT,
            sender_username TEXT, create_time INTEGER, local_type INTEGER, content TEXT
        );
        """
    )
    conn.execute("INSERT INTO meta VALUES ('self_username', 'demo_self')")
    conn.execute("INSERT INTO sessions VALUES ('10000000001@chatroom', 'room', '测试核心群')")
    conn.execute("INSERT INTO contacts VALUES ('demo_alice', '', '林产品', 0)")
    conn.execute("INSERT INTO contacts VALUES ('demo_self', '', '我方负责人', 0)")
    conn.execute("INSERT INTO chatroom_members VALUES ('10000000001@chatroom', 'demo_alice', '林产品-群昵称')")
    rows = [
        ("message_0.db", 1, "10000000001@chatroom", "demo_alice", now - 600, 1, "支付回调接口阻塞了，暂时无法上线。"),
        ("message_0.db", 2, "10000000001@chatroom", "demo_self", now - 300, 1, "我会今天 18:00 前提交修复补丁。"),
        ("message_0.db", 3, "10000000001@chatroom", "demo_alice", now - 120, 1, "普通闲聊消息不应触发候选。"),
    ]
    conn.executemany(
        "INSERT INTO messages (source_file, local_id, session_username, sender_username, create_time, local_type, content) VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def build_fake_im_mcp(src_root: Path, now: int) -> None:
    pkg = src_root / "wechat_mcp"
    (pkg / "adapters").mkdir(parents=True)
    (pkg / "tools").mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "adapters" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "tools" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "config.py").write_text("DB_PATH = None\n", encoding="utf-8")
    (pkg / "adapters" / "avatars.py").write_text("USER_WECHAT_DIR = None\n", encoding="utf-8")
    (pkg / "tools" / "key_tool.py").write_text(
        "import logging\n"
        "def decrypt_all(src, dst, keys):\n"
        "    logging.warning('合并 WAL 后校验未通过: message_0.db')\n"
        "    return {'success': 2, 'failed': 0}\n",
        encoding="utf-8",
    )
    (pkg / "database.py").write_text(
        f"""
import sqlite3
from pathlib import Path

DB_PATH = None

def sync_data(force=True):
    conn = sqlite3.connect(DB_PATH)
    conn.executescript('''
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE sessions (username TEXT PRIMARY KEY, type TEXT, display_name TEXT);
        CREATE TABLE contacts (username TEXT PRIMARY KEY, alias TEXT, display_name TEXT, type INTEGER);
        CREATE TABLE chatroom_members (chatroom_username TEXT, member_username TEXT, display_name TEXT, PRIMARY KEY(chatroom_username, member_username));
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT, local_id INTEGER, session_username TEXT,
            sender_username TEXT, create_time INTEGER, local_type INTEGER, content TEXT
        );
    ''')
    conn.execute("INSERT INTO sessions VALUES ('10000000001@chatroom', 'room', '测试核心群')")
    conn.execute("INSERT INTO contacts VALUES ('demo_bob', '', '陈研发', 0)")
    conn.execute(
        "INSERT INTO messages (source_file, local_id, session_username, sender_username, create_time, local_type, content) VALUES (?,?,?,?,?,?,?)",
        ('message_0.db', 99, '10000000001@chatroom', 'demo_bob', {now - 60}, 1, '版本发布截止时间改到明晚 20:00。')
    )
    conn.commit()
    conn.close()
    return {{'status': 'success'}}

def release_connections():
    return None
""",
        encoding="utf-8",
    )


class WeChatSyncKitTests(unittest.TestCase):
    def test_classify_rules(self) -> None:
        self.assertEqual(tracker.classify("接口阻塞，暂时无法联调"), "风险或变更候选")
        self.assertEqual(tracker.classify("方案提交截止时间为周五 18:00"), "截止候选")
        self.assertEqual(tracker.classify("请运营今天完成数据核对"), "行动候选")
        self.assertEqual(tracker.classify("下周二 10:00 项目终验答辩"), "里程碑候选")
        self.assertIsNone(tracker.classify("好的收到"))

    def test_refresh_from_app_db_and_signal_triage(self) -> None:
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            app_db = Path(tmp) / "app.db"
            build_synthetic_app_db(app_db, now)

            tracker.init_workspace(ws, [{"id": "10000000001@chatroom", "group": "测试核心群", "project": "Demo项目"}])
            metrics = tracker.refresh_workspace(ws, app_db=app_db, days=7)
            self.assertEqual(metrics["exit_code"], 0)
            self.assertEqual(metrics["health"], "可用")
            self.assertEqual(metrics["messages_seen"], 3)
            self.assertEqual(metrics["messages_new"], 3)
            self.assertTrue((ws / "signals.json").exists())
            self.assertTrue((ws / "board.html").exists())
            signals = json.loads((ws / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(signals["self_message_count"], 1)
            self.assertEqual(len(signals["my_interactions"]), 1)
            grp = signals["projects"][0]
            self.assertIn("relevance", grp)
            self.assertGreater(grp["relevance"]["score"], 0)
            self.assertTrue(grp["recent_messages"])
            self.assertTrue(grp["summary"])

            sig = tracker.query_signals(ws, days=7)
            self.assertEqual(sig["total"], 2)
            self.assertEqual(sig["items"][0]["sender"], "我方负责人")
            self.assertTrue(sig["items"][0]["is_self"])
            self.assertEqual(sig["items"][1]["sender"], "林产品-群昵称")

            uid = sig["items"][0]["uid"]
            res = tracker.update_signal_status(ws, uid, "reviewed")
            self.assertEqual(res["updated"], 1)
            reviewed = tracker.query_signals(ws, status="reviewed")
            self.assertEqual(reviewed["total"], 1)

    def test_discover_and_track_all_groups(self) -> None:
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            app_db = Path(tmp) / "app.db"
            build_synthetic_app_db(app_db, now)
            conn = sqlite3.connect(app_db)
            conn.execute("INSERT INTO sessions VALUES ('10000000002@chatroom', 'room', '新增业务群')")
            conn.execute(
                "INSERT INTO messages (source_file, local_id, session_username, sender_username, create_time, local_type, content) VALUES (?,?,?,?,?,?,?)",
                ("message_0.db", 10, "10000000002@chatroom", "demo_alice", now - 90, 1, "请今天完成客户验收材料提交。"),
            )
            conn.commit()
            conn.close()

            disc = tracker.discover_groups(ws, app_db=app_db, days=0)
            self.assertEqual(disc["count"], 2)
            self.assertTrue((ws / "rooms_cache.json").exists())

            metrics = tracker.refresh_workspace(ws, app_db=app_db, days=7, track_all=True)
            self.assertEqual(metrics["exit_code"], 0)
            self.assertEqual(metrics["groups"], 2)
            self.assertEqual(len(tracker.load_projects(ws)), 2)

    def test_refresh_via_fake_im_mcp_detects_wal_fallback(self) -> None:
        now = int(time.time())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            fake_src = Path(tmp) / "fake_im_mcp_src"
            db_storage = Path(tmp) / "db_storage"
            db_storage.mkdir()
            build_fake_im_mcp(fake_src, now)

            tracker.init_workspace(root, [{"id": "10000000001@chatroom", "group": "测试核心群", "project": "Demo项目"}])
            keys_path = root / "keys.json"
            keys_path.write_text(json.dumps({"_db_dir": str(db_storage)}), encoding="utf-8")

            # Clear any cached module to ensure clean import of fake_im_mcp
            for mod_name in [k for k in sys.modules if k == "wechat_mcp" or k.startswith("wechat_mcp.")]:
                sys.modules.pop(mod_name, None)

            metrics = tracker.refresh_workspace(
                root,
                im_mcp_src=fake_src,
                keys_file=keys_path,
                allow_custom_source=True,
            )
            self.assertEqual(metrics["exit_code"], 0)
            self.assertEqual(metrics["health"], "部分 WAL 回退")
            self.assertEqual(metrics["wal_fallbacks"], 1)
            self.assertIn("message_0.db", metrics["warning"])

    def test_demo_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "demo_ws"
            rc = cli.main(["--root", str(ws), "demo"])
            self.assertEqual(rc, 0)
            self.assertTrue((ws / "board.html").exists())
            payload = json.loads((ws / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], "1.0")
            self.assertGreaterEqual(payload["total_candidates"], 4)

    def test_group_digests_and_tracked_events_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ev_ws"
            tracker.init_workspace(ws, [{"id": "10000000099@chatroom", "group": "研发协同群", "project": "Demo项目"}])
            tracker.upsert_group_digest(
                ws,
                group_id="10000000099@chatroom",
                discussion_summary="本周围绕接口联调和发布窗口讨论，确认周五前锁定版本。",
                key_points=["接口联调周三完成", "周五 18:00 封版"],
                relevance_note="与我负责的后端联调直接相关。",
                my_next_step="周三前提交回归报告。",
            )
            ev = tracker.upsert_tracked_event(
                ws,
                event_id="ev-release-window",
                group_id="10000000099@chatroom",
                title="周五封版前完成接口联调",
                category="截止节点",
                status="action_needed",
                priority="high",
                relevance="直接相关",
                owner="林产品",
                due_text="周五 18:00",
                summary="需在周五封版前完成支付回调接口联调并归档回归日志。",
                next_action="先跑沙箱回调验证。",
                timeline=[{"time": "12-01 09:00", "text": "群内确认周五 18:00 封版"}],
            )
            self.assertTrue(ev["ok"])
            self.assertEqual(ev["event_id"], "ev-release-window")
            updated = tracker.update_tracked_event_status(ws, "ev-release-window", status="resolved", note="联调已通过")
            self.assertEqual(updated["status"], "resolved")

            rebuilt = tracker.rebuild_outputs_from_db(ws)
            self.assertTrue(rebuilt["ok"])
            self.assertEqual(rebuilt["events"], 1)
            payload = json.loads((ws / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(len(payload["events"]), 1)
            self.assertEqual(payload["events"][0]["status"], "resolved")
            self.assertEqual(len(payload["events"][0]["timeline"]), 2)
            self.assertEqual(payload["projects"][0]["digest"]["my_next_step"], "周三前提交回归报告。")


if __name__ == "__main__":
    unittest.main()
