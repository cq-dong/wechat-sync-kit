#!/usr/bin/env python3
"""Export one im-mcp WeChat session locally, including playable voice clips."""

import argparse
import collections
import csv
import ctypes
import ctypes.util
import datetime as dt
import hashlib
import html
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import sys
import tempfile
import urllib.parse
import wave
import xml.etree.ElementTree as ET


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def init_opus():
    candidates = [ctypes.util.find_library("opus"), "/opt/homebrew/lib/libopus.dylib", "libopus.so.0"]
    for path in filter(None, candidates):
        try:
            lib = ctypes.CDLL(path)
            lib.opus_decoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                        ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
            lib.opus_decode.restype = ctypes.c_int
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
            return lib
        except OSError:
            pass
    return None


def write_wav(path, pcm, rate=16000):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    with wave.open(str(path), "rb") as handle:
        if not handle.getnframes():
            raise ValueError("empty decoded audio")
        return round(handle.getnframes() / handle.getframerate(), 2)


def decode_voice(data, output, opus):
    if data.startswith((b"\x02#!SILK_V3", b"#!SILK_V3")):
        try:
            import pilk
        except ImportError as exc:
            raise RuntimeError("SILK decoder missing: install pilk in an isolated environment") from exc
        with tempfile.TemporaryDirectory(prefix="voice-", dir=output.parent) as tmp:
            silk, pcm = Path(tmp) / "clip.silk", Path(tmp) / "clip.pcm"
            silk.write_bytes(data)
            pilk.decode(str(silk), str(pcm), pcm_rate=16000)
            if not pcm.is_file() or pcm.stat().st_size == 0:
                raise ValueError("SILK decoder produced no audio")
            return write_wav(output, pcm.read_bytes()), "silk"
    if data.startswith(b"#!OPUS_RAW_V1"):
        if opus is None:
            raise RuntimeError("Opus decoder missing: install system libopus")
        if len(data) < 16:
            raise ValueError("short Opus header")
        error = ctypes.c_int()
        decoder = opus.opus_decoder_create(16000, 1, ctypes.byref(error))
        if not decoder or error.value:
            raise ValueError("Opus decoder initialization failed")
        frames, position = [], 16
        try:
            while position < len(data):
                if position + 2 > len(data):
                    raise ValueError("truncated Opus packet header")
                size = struct.unpack_from("<H", data, position)[0]
                position += 2
                if size == 0 or position + size > len(data):
                    raise ValueError("invalid Opus packet size")
                packet = ctypes.create_string_buffer(data[position:position + size])
                position += size
                pcm = (ctypes.c_int16 * 1920)()
                count = opus.opus_decode(decoder, packet, size, pcm, 1920, 0)
                if count <= 0:
                    raise ValueError("Opus packet decoding failed")
                frames.append(bytes(pcm)[:count * 2])
        finally:
            opus.opus_decoder_destroy(decoder)
        return write_wav(output, b"".join(frames)), "opus"
    raise ValueError("unsupported voice encoding")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-db", type=Path, required=True)
    parser.add_argument("--decrypted-dir", type=Path, required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--start", required=True, help="inclusive local date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="inclusive local date YYYY-MM-DD")
    parser.add_argument("--output", type=Path, required=True, help="new output directory")
    parser.add_argument("--wechat-root", type=Path, help="optional account file root for local attachments")
    parser.add_argument("--text-only", action="store_true", help="omit voice audio")
    return parser.parse_args()


def parse_app_message(raw):
    """Return useful public-facing XML fields without exporting credential-bearing raw XML."""
    if raw is None:
        return {}
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            import zstandard
            raw = zstandard.ZstdDecompressor().decompress(raw, max_output_size=16 * 1024 * 1024)
        except Exception as exc:
            return {"error": "compressed message metadata unavailable: " + type(exc).__name__}
    try:
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
    except (ET.ParseError, UnicodeError):
        return {"error": "message metadata could not be parsed"}
    app = root.find(".//appmsg")
    if app is None:
        return {}
    result = {}
    for key in ("title", "des", "url", "md5"):
        node = app.find(key)
        if node is not None and node.text and node.text.strip():
            result[key] = node.text.strip()
    if result.get("url") and urllib.parse.urlsplit(result["url"]).scheme not in ("http", "https"):
        result.pop("url")
    record = app.find("recorditem")
    if record is not None and record.text:
        try:
            embedded = ET.fromstring(record.text)
            parts = []
            for item in embedded.findall(".//dataitem"):
                fields = []
                for key in ("sourcename", "sourcetime", "datatitle", "datadesc", "datacontent"):
                    node = item.find(key)
                    if node is not None and node.text and node.text.strip():
                        fields.append(node.text.strip())
                if fields:
                    parts.append(" | ".join(fields))
            if parts:
                result["forwarded"] = parts
        except ET.ParseError:
            result["error"] = "forwarded record could not be parsed"
    return result


def main():
    args = parse_args()
    start = dt.datetime.strptime(args.start, "%Y-%m-%d")
    stop = dt.datetime.strptime(args.end, "%Y-%m-%d") + dt.timedelta(days=1)
    if stop <= start:
        raise ValueError("end must not precede start")
    if not args.app_db.is_file() or not args.decrypted_dir.is_dir():
        raise ValueError("index database or decrypted snapshot does not exist")
    args.output.mkdir(mode=0o700, parents=False, exist_ok=False)
    os.chmod(args.output, 0o700)
    audio_dir = args.output / "音频"
    audio_dir.mkdir(mode=0o700)
    db = readonly(args.app_db)
    db.row_factory = sqlite3.Row
    timestamp = db.execute("SELECT max(create_time) FROM messages").fetchone()[0] or 0
    unit = 1000 if timestamp > 10**11 else 1
    bounds = (args.session_id, int(start.timestamp() * unit), int(stop.timestamp() * unit))
    rows = db.execute("""SELECT m.*, c.display_name AS sender_display
        FROM messages m LEFT JOIN contacts c ON c.username=m.sender_username
        WHERE m.session_username=? AND m.create_time>=? AND m.create_time<?
        ORDER BY m.create_time, m.id""", bounds).fetchall()
    table = "Msg_" + hashlib.md5(args.session_id.encode("utf-8")).hexdigest()
    media = []
    for path in sorted((args.decrypted_dir / "message").glob("media_*.db")):
        connection = readonly(path)
        try:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='VoiceInfo'").fetchone():
                media.append((path, connection))
            else:
                connection.close()
        except sqlite3.Error:
            connection.close()
    opus = init_opus() if not args.text_only else None
    stats = collections.Counter()
    voice_index, records = [], []
    server_cache = {}
    for row in rows:
        stamp = dt.datetime.fromtimestamp(row["create_time"] / unit).strftime("%Y-%m-%d %H:%M:%S")
        sender = row["sender_display"] or row["sender_username"] or "未知"
        record = {"id": row["id"], "time": stamp, "sender": sender, "type": row["local_type"],
                  "content": row["content"] or "[内容为空]", "audio": "", "detail": ""}
        if row["local_type"] == 34 and not args.text_only:
            matches = []
            for _, connection in media:
                try:
                    matches.extend(connection.execute("""SELECT v.voice_data, v.svr_id
                        FROM VoiceInfo v JOIN Name2Id n ON n.rowid=v.chat_name_id
                        WHERE n.user_name=? AND v.local_id=? AND v.create_time=?""",
                        (args.session_id, row["local_id"], row["create_time"])).fetchall())
                except sqlite3.Error:
                    stats["voice_lookup_error"] += 1
            raw_source = args.decrypted_dir / "message" / Path(row["source_file"] or "").name
            if matches and raw_source.is_file():
                try:
                    if raw_source not in server_cache:
                        source_connection = readonly(raw_source)
                        try:
                            voice_rows = source_connection.execute(
                                f'SELECT local_id, create_time, server_id FROM "{table}" WHERE local_type=34 AND create_time>=? AND create_time<?',
                                bounds[1:]).fetchall()
                            indexed = collections.defaultdict(list)
                            for local_id, timestamp, server_id in voice_rows:
                                indexed[(local_id, timestamp)].append(server_id)
                            server_cache[raw_source] = indexed
                        finally:
                            source_connection.close()
                    server_rows = server_cache[raw_source].get((row["local_id"], row["create_time"]), [])
                    if len(server_rows) == 1 and server_rows[0]:
                        matches = [match for match in matches if match[1] == server_rows[0]]
                except sqlite3.Error:
                    pass
            audio = {"message_id": row["id"], "status": "missing"}
            if len(matches) == 1 and matches[0][0]:
                blob = matches[0][0]
                path = audio_dir / (dt.datetime.fromtimestamp(row["create_time"] / unit).strftime("%Y%m%d-%H%M%S") + f"-{row['id']}.wav")
                try:
                    duration, kind = decode_voice(blob, path, opus)
                    audio.update(status="playable", path=f"音频/{path.name}", format=kind, seconds=duration)
                    record["audio"] = audio["path"]
                    stats["playable"] += 1
                except (RuntimeError, ValueError, OSError) as exc:
                    if path.exists():
                        path.unlink()
                    raw = path.with_suffix(".silk" if b"SILK_V3" in blob[:12] else ".opusraw" if blob.startswith(b"#!OPUS") else ".bin")
                    raw.write_bytes(blob)
                    audio.update(status="raw_only", path=f"音频/{raw.name}", error=str(exc))
                    record["audio"] = audio["path"]
                    stats["raw_only"] += 1
            elif len(matches) > 1:
                audio["status"] = "ambiguous"
                stats["ambiguous"] += 1
            else:
                stats["missing"] += 1
            voice_index.append(audio)
        records.append(record)
    for _, conn in media:
        conn.close()
    # Independently compare index rows with the decrypted source table when available.
    source_count = 0
    source_keys = set()
    source_files = set()
    raw_messages = {}
    for path in sorted((args.decrypted_dir / "message").glob("*.db")):
        try:
            conn = readonly(path)
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if exists:
                source_files.add(path.name)
                columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                keys = conn.execute(f'SELECT local_id, create_time, local_type FROM "{table}" WHERE create_time>=? AND create_time<?', bounds[1:]).fetchall()
                source_count += len(keys)
                source_keys.update((path.name, *key) for key in keys)
                if "message_content" in columns:
                    for local_id, timestamp, local_type, content in conn.execute(
                            f'SELECT local_id, create_time, local_type, message_content FROM "{table}" WHERE create_time>=? AND create_time<?', bounds[1:]):
                        raw_messages[(path.name, local_id, timestamp, local_type)] = content
            conn.close()
        except sqlite3.Error:
            stats["source_read_error"] += 1
    stats.update(messages=len(records), voice_messages=sum(r["type"] == 34 for r in records),
                 source_messages=source_count, source_tables=len(source_files))
    index_keys = {(r["source_file"], r["local_id"], r["create_time"], r["local_type"]) for r in rows}
    stats["source_only"] = len(source_keys - index_keys)
    stats["index_only"] = len(index_keys - source_keys)
    for row, record in zip(rows, records):
        if (row["local_type"] & 0xffffffff) != 49:
            continue
        raw = raw_messages.get((row["source_file"], row["local_id"], row["create_time"], row["local_type"]))
        details = parse_app_message(raw)
        if details.get("error"):
            stats["metadata_unavailable"] += 1
        descriptions = []
        if details.get("des") and details["des"] not in record["content"]:
            descriptions.append("描述：" + details["des"])
        if details.get("url"):
            descriptions.append("链接：" + details["url"])
        if details.get("forwarded"):
            descriptions.append("合并转发内容：\n" + "\n".join(details["forwarded"]))
        record["detail"] = "\n".join(descriptions)
        record["_file_md5"] = details.get("md5", "")
    # Attachments are opt-in and require metadata plus an MD5 match within the specified root.
    if args.wechat_root:
        attachment_dir = args.output / "聊天附件"
        attachment_dir.mkdir(mode=0o700)
        files = db.execute("SELECT md5, rel_path FROM media_files WHERE kind='file'").fetchall()
        by_name = collections.defaultdict(list)
        for md5, rel in files:
            if md5 and rel:
                by_name[Path(rel).name].append((md5, rel))
        for record in records:
            if not record["content"].startswith("[文件] "):
                continue
            if not record.get("_file_md5"):
                stats["attachment_missing_or_ambiguous"] += 1
                continue
            matches = [item for item in by_name.get(record["content"][5:], [])
                       if item[0].lower() == record["_file_md5"].lower()]
            valid = []
            for digest, rel in matches:
                candidate = (args.wechat_root / rel).resolve()
                if candidate.is_relative_to(args.wechat_root.resolve()) and candidate.is_file():
                    if hashlib.md5(candidate.read_bytes()).hexdigest() == digest:
                        valid.append((candidate, digest))
            if len(valid) != 1:
                stats["attachment_missing_or_ambiguous"] += 1
                continue
            src, digest = valid[0]
            dst = attachment_dir / src.name
            if dst.exists() and hashlib.md5(dst.read_bytes()).hexdigest() != digest:
                dst = attachment_dir / f"{src.stem}-{digest[:8]}{src.suffix}"
            if not dst.exists():
                shutil.copyfile(src, dst)
            record["attachment"] = f"聊天附件/{dst.name}"
            stats["attachment_linked"] += 1
    db.close()
    esc = lambda v: html.escape(str(v or ""), quote=True)
    page = ["<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>",
            "<title>微信聊天记录</title><style>body{font:16px/1.6 system-ui;max-width:900px;margin:auto;padding:1em;background:#f4f6f3}article{background:white;padding:1em;border-radius:8px;margin:.5em 0;white-space:pre-wrap;overflow-wrap:anywhere}.meta{font-size:13px;color:#59675f}audio{display:block;max-width:100%}</style>",
            f"<h1>微信聊天记录</h1><p>{esc(args.start)} 至 {esc(args.end)}，{len(records)} 条。仅包含本机快照可读取的数据；多媒体、撤回和未同步消息可能不完整。</p>"]
    text = [f"微信聊天记录 {args.start} 至 {args.end}，{len(records)} 条", "仅包含本机快照可读取的数据。", ""]
    last_day = ""
    for rec in records:
        day = rec["time"][:10]
        if day != last_day:
            page.append(f"<h2>{esc(day)}</h2>")
            last_day = day
        page.append(f'<article><div class="meta">{esc(rec["time"])} · {esc(rec["sender"])}</div>{esc(rec["content"])}')
        line = f'[{rec["time"]}] {rec["sender"]}\n{rec["content"]}'
        if rec["detail"]:
            page.append("<div>" + esc(rec["detail"]) + "</div>")
            line += "\n" + rec["detail"]
        for field in ("audio", "attachment"):
            if rec.get(field):
                url = urllib.parse.quote(rec[field], safe="/")
                if field == "audio" and rec[field].endswith(".wav"):
                    page.append(f'<audio controls preload="none" src="{url}"></audio>')
                page.append(f'<a href="{url}">{"语音文件" if field == "audio" else "附件"}</a>')
                line += "\n" + rec[field]
        page.append("</article>")
        text.extend([line, ""])
    page.append("</html>")
    (args.output / "聊天记录.html").write_text("\n".join(page), encoding="utf-8")
    (args.output / "聊天记录.txt").write_text("\n".join(text), encoding="utf-8")
    with (args.output / "聊天记录.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "time", "sender", "type", "content", "audio", "detail", "attachment"], extrasaction="ignore")
        writer.writeheader()
        for record in records:
            safe = {k: ("'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else v)
                    for k, v in record.items()}
            writer.writerow(safe)
    (args.output / "语音索引.json").write_text(json.dumps(voice_index, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output / "导出统计.json").write_text(json.dumps(dict(stats), ensure_ascii=False, indent=2), encoding="utf-8")
    for path in args.output.rglob("*"):
        if path.is_file():
            os.chmod(path, 0o600)
    print(json.dumps(dict(stats), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"导出失败: {exc}", file=sys.stderr)
        raise SystemExit(1)
