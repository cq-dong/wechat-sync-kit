---
name: wechat-sync-kit
description: 使用 wechat-sync-kit 与 im-mcp 在本机同步授权的微信群项目信号、查询发言人与风险/截止/行动事项、或按会话和日期导出带可播放语音的 HTML/TXT/CSV 聊天归档。支持 MCP Server 与 CLI 两种接入方式。
---

# wechat-sync-kit 本地微信同步与归档技能

本技能把本机授权的微信数据（基于开源 `im-mcp` 解密与索引）接入 Claude Code / Codex：既可以通过内置 MCP 服务 (`wechat-sync-mcp`) 实时查群信号、触发增量同步，也可以按会话与日期导出带内嵌可播放语音的离线 HTML/TXT/CSV 归档。

## 红线与隐私约束

1. **只处理用户明确点名的会话或任务**，不做未授权的全量扫描或外传。
2. **严禁打印或提交密钥 (`keys.json`)、原始明文库 (`*.db`)、真实聊天原文或附件**，严禁向任何第三方上传。
3. **严禁修改正式微信安装或关闭 SIP**；若本机尚未拿到密钥，明确说明并交由用户在本机 `im-mcp` 流程中完成授权。
4. **语音默认保留可播放 WAV 原声，绝不自动跑 ASR 转写**，除非用户明确要求转写。
5. **如实汇报数据新鲜度与缺口**：WAL 回退库、本地缺失附件、图片/视频占位符都必须原样提示，不得声称 100% 完整。

## 工具优先顺序（MCP → CLI → 导出脚本）

### 1. 优先使用 `wechat-sync` MCP 工具

若宿主已注册 `wechat-sync-mcp`，直接按场景调用：

- `get_sync_status`：先检查最近同步时间、WAL 回退数与产物路径。
- `refresh_wechat_signals`：对接 `im-mcp` 运行「解密 → WAL 校验 → 重建索引 → 增量入库 → 输出 `signals.json` 与 `board.html`」（支持 `track_all` 一键追踪活跃群）。
- `discover_wechat_groups`：扫描本机活跃微信群并查看各群近期消息量与追踪状态。
- `list_tracked_projects` / `add_or_update_tracked_group`：查看或维护追踪群与项目的映射关系。
- `get_project_signals`：按 `project` / `group_id` / `kind` / `sender` / `status` 查询待复核事项。
- `mark_signal_status`：将某条信号标记为 `reviewed` 或 `dismissed`。
- `save_group_digest`：把对某群近期讨论的人工/Agent 摘要、要点、相关性判断和下一步建议持久化到 `project.db`。
- `upsert_wechat_event`：沉淀或更新某个跨消息的微信追踪事件（标题、时间线、负责人、截止节点与状态）。
- `export_session_chat`：导出指定会话的离线 HTML/TXT/CSV 及可播放 WAV 语音。

### 2. CLI 工作流（无 MCP 或定时任务时）

```bash
# 初始化私有工作目录（权限 0700）
wechat-sync init-config

# 零隐私脱敏演示（先看效果）
wechat-sync demo

# 接入 im-mcp 刷新真实工作群
wechat-sync refresh \
  --im-mcp-src /path/to/im-mcp/src \
  --keys-file "$WECHAT_SYNC_ROOT/keys.json" \
  --days 7

# 扫描本机近期活跃群（可用于筛选追踪列表）
wechat-sync discover-groups --days 30

# 查询待复核的风险与截止候选
wechat-sync signals --kind 风险或变更候选 --status pending
```

### 3. 单会话完整聊天 + 可播放语音导出

直接调用 `wechat-sync export` 或本技能自带脚本 `scripts/export_wechat.py`（只读源库，绝不覆盖非空输出目录）：

```bash
python3 <skill_dir>/scripts/export_wechat.py \
  --app-db <path/to/app.db> \
  --decrypted-dir <path/to/decrypted_dbs> \
  --session "<联系人备注、昵称或 wxid/群ID>" \
  --start 2026-10-29 \
  --end 2026-11-29 \
  --out <目标输出目录>
```

常用可选参数：
- `--skip-voice`：跳过语音提取与解码。
- `--copy-files --account-dir <xwechat_files账号目录>`：按消息级 MD5 严格核验并复制本地附件。
- `--tz Asia/Shanghai`：导出时区（默认 `Asia/Shanghai`）。

## 输出产物与下游联动

- `project.db`：去重后的群消息与候选事项库（含 `sender` / `sender_id` / `is_self` / `status`）。
- `signals.json`：标准化信号导出（`schema_version: "1.0"`），可直接喂给 `claude-command-board` 或其他 Agent 看板。
- `board.html`：纯本地单文件交互看板，浏览器离线可开。
- `status.json`：最近一次同步健康状态、耗时与 WAL 告警。
