"""Render a standalone, offline-friendly HTML project signal board."""

from __future__ import annotations

import html
import json
from typing import Any


def render_html_board(payload: dict[str, Any]) -> str:
    """Return a single-file interactive HTML board with zero external CDN dependencies."""
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    health = str(payload.get("health", "未知"))
    health_class = (
        "status-ok"
        if health in ("可用", "演示数据")
        else ("status-err" if health == "刷新失败" else "status-warn")
    )
    warning = payload.get("warning")
    warning_html = (
        f'<div class="banner banner-warn"><strong>同步提示</strong>'
        f"<span>{html.escape(str(warning))}</span></div>"
        if warning
        else ""
    )
    days = int(payload.get("window_days", 7))
    title = html.escape(str(payload.get("title") or "WeChat Sync Kit · 项目信号看板"))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{title}</title>
  <style>
    :root {{
      --bg: #f4f3ee; --surface: #fcfbf8; --surface-alt: #f0eee7;
      --ink: #1c1e1d; --muted: #616763; --line: #dedad0;
      --accent: #1d5c4c; --accent-soft: #e4f0ec;
      --warn: #8c5319; --warn-soft: #f8ecd9;
      --risk: #9e2a2b; --risk-soft: #f8e2e2;
      --deadline: #994a15; --deadline-soft: #fbead8;
      --action: #1c4e80; --action-soft: #e2edf8;
      --milestone: #275d45; --milestone-soft: #e3f1ea;
      --radius: 12px;
      --shadow: 0 1px 2px rgba(20,24,22,.05), 0 8px 24px rgba(20,24,22,.04);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: var(--bg); color: var(--ink); line-height: 1.55;
    }}
    .shell {{ max-width: 1180px; margin: 0 auto; padding: 28px 20px 56px; }}
    .topbar {{
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start;
      gap: 16px; padding-bottom: 20px; border-bottom: 1px solid var(--line);
    }}
    .title-group h1 {{ margin: 0; font-size: 26px; font-weight: 700; letter-spacing: -.02em; }}
    .subtitle {{ margin: 6px 0 0; color: var(--muted); font-size: 13px; }}
    .status-pill {{
      display: inline-flex; align-items: center; gap: 8px; padding: 7px 13px;
      border-radius: 999px; font-size: 13px; font-weight: 600; white-space: nowrap;
    }}
    .status-pill::before {{ content: ""; width: 8px; height: 8px; border-radius: 50%; background: currentColor; }}
    .status-ok {{ background: var(--accent-soft); color: var(--accent); }}
    .status-warn {{ background: var(--warn-soft); color: var(--warn); }}
    .status-err {{ background: var(--risk-soft); color: var(--risk); }}
    .banner {{
      margin-top: 16px; padding: 12px 16px; border-radius: var(--radius);
      display: flex; flex-wrap: wrap; gap: 8px 12px; font-size: 13px; align-items: baseline;
    }}
    .banner-warn {{ background: var(--warn-soft); color: var(--warn); border: 1px solid rgba(140,83,25,.2); }}
    .metrics {{
      display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px; margin-top: 20px;
    }}
    .metric {{
      background: var(--surface); border: 1px solid var(--line);
      border-radius: var(--radius); padding: 16px 18px; box-shadow: var(--shadow);
    }}
    .metric-label {{ font-size: 12px; color: var(--muted); }}
    .metric-value {{ margin-top: 6px; font-size: 24px; font-weight: 700; font-variant-numeric: tabular-nums; }}
    .metric-sub {{ margin-top: 4px; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
    .layout {{
      display: grid; grid-template-columns: 280px minmax(0, 1fr);
      gap: 20px; margin-top: 22px; align-items: start;
    }}
    .panel {{
      background: var(--surface); border: 1px solid var(--line);
      border-radius: var(--radius); padding: 16px; box-shadow: var(--shadow);
    }}
    .panel-title {{ margin: 0 0 12px; font-size: 14px; font-weight: 700; }}
    .project-list {{ display: flex; flex-direction: column; gap: 8px; }}
    .project-btn {{
      width: 100%; text-align: left; background: transparent; border: 1px solid var(--line);
      border-radius: 10px; padding: 11px 12px; cursor: pointer; color: inherit;
    }}
    .project-btn:hover {{ background: var(--surface-alt); }}
    .project-btn.active {{ background: var(--accent-soft); border-color: var(--accent); }}
    .project-name {{ font-size: 14px; font-weight: 600; display: flex; justify-content: space-between; gap: 8px; }}
    .project-meta {{ margin-top: 4px; font-size: 12px; color: var(--muted); }}
    .project-section-label {{ margin: 12px 0 6px; font-size: 11px; font-weight: 700; color: var(--muted); }}
    .toolbar {{
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
      justify-content: space-between; margin-bottom: 14px;
    }}
    .filters {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .chip {{
      border: 1px solid var(--line); background: var(--surface); color: var(--ink);
      border-radius: 999px; padding: 6px 12px; font-size: 13px; cursor: pointer;
    }}
    .chip.active {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
    .search-box {{
      min-width: 220px; flex: 0 1 260px; padding: 8px 12px; border-radius: 10px;
      border: 1px solid var(--line); background: #fff; font-size: 13px; color: var(--ink);
    }}
    .cards {{ display: flex; flex-direction: column; gap: 12px; }}
    .card {{
      background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
      padding: 16px 18px; box-shadow: var(--shadow);
    }}
    .card.reviewed {{ opacity: .62; border-style: dashed; }}
    .card-head {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; }}
    .card-tags {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
    .tag {{ display: inline-block; padding: 3px 9px; border-radius: 6px; font-size: 12px; font-weight: 600; }}
    .tag-risk {{ background: var(--risk-soft); color: var(--risk); }}
    .tag-deadline {{ background: var(--deadline-soft); color: var(--deadline); }}
    .tag-action {{ background: var(--action-soft); color: var(--action); }}
    .tag-milestone {{ background: var(--milestone-soft); color: var(--milestone); }}
    .meta-inline {{ font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
    .card-body {{ margin: 12px 0; font-size: 15px; word-break: break-word; }}
    .card-foot {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 10px; padding-top: 10px; border-top: 1px solid var(--line); font-size: 12px; color: var(--muted);
    }}
    .card-actions {{ display: flex; align-items: center; gap: 8px; }}
    .btn-ghost {{
      border: 1px solid var(--line); background: #fff; color: var(--ink);
      border-radius: 8px; padding: 5px 10px; font-size: 12px; cursor: pointer;
    }}
    .btn-ghost.done {{ background: var(--accent-soft); color: var(--accent); border-color: rgba(29,92,76,.35); }}
    .empty {{
      background: var(--surface); border: 1px dashed var(--line); border-radius: var(--radius);
      padding: 32px 20px; text-align: center; color: var(--muted); font-size: 14px;
    }}
    .footnote {{ margin-top: 14px; font-size: 12px; color: var(--muted); }}
    @media (max-width: 860px) {{
      .metrics {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .layout {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="title-group">
        <h1>{title}</h1>
        <p class="subtitle">最近刷新 {html.escape(str(payload.get("generated_at_text", "无")))} · 最近可用快照 {html.escape(str(payload.get("last_usable_text", "无")))} · 纯本地离线渲染</p>
      </div>
      <div class="status-pill {health_class}">{html.escape(health)}</div>
    </header>
    {warning_html}
    <section class="metrics">
      <div class="metric">
        <div class="metric-label">追踪群数</div>
        <div class="metric-value">{len(payload.get("projects", []))}</div>
        <div class="metric-sub">最近 {days} 天窗口</div>
      </div>
      <div class="metric">
        <div class="metric-label">窗口期群消息</div>
        <div class="metric-value">{payload.get("total_messages", 0)}</div>
        <div class="metric-sub">本轮新增 {payload.get("messages_new", 0)} 条 · 最新 {html.escape(str(payload.get("latest_message_text", "无")))}</div>
      </div>
      <div class="metric">
        <div class="metric-label">待复核事项</div>
        <div class="metric-value">{payload.get("total_candidates", 0)}</div>
        <div class="metric-sub" id="metric-reviewed-sub">已复核 0 条</div>
      </div>
      <div class="metric">
        <div class="metric-label">本轮刷新耗时</div>
        <div class="metric-value">{html.escape(str(payload.get("seconds", 0)))}s</div>
        <div class="metric-sub">解密 {html.escape(str(payload.get("databases") or 0))} 库 · WAL 回退 {payload.get("wal_fallbacks", 0)}</div>
      </div>
    </section>
    <main class="layout">
      <aside class="panel">
        <h2 class="panel-title">追踪项目与群</h2>
        <div class="project-list" id="project-list"></div>
        <p class="footnote">来源编号对应分库名与 local_id，可回微信按群与发言时间核对原文。</p>
      </aside>
      <section>
        <div class="toolbar">
          <div class="filters" id="kind-filters"></div>
          <input class="search-box" id="search-input" type="search" placeholder="筛选原文、发言人或群名" />
        </div>
        <div class="cards" id="cards"></div>
      </section>
    </main>
  </div>
  <script>
    const DATA = {safe_json};
    const STORAGE_KEY = "wechat-sync-kit-reviewed-v1";
    const KIND_CLASS = {{
      "风险或变更候选": "tag-risk",
      "截止候选": "tag-deadline",
      "行动候选": "tag-action",
      "里程碑候选": "tag-milestone"
    }};
    const state = {{ scopeType: "all", scopeValue: "all", kind: "all", query: "", reviewed: new Set() }};
    for (const item of DATA.items || []) {{
      if (item.status === "reviewed") state.reviewed.add(item.uid);
    }}
    try {{
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
      if (Array.isArray(saved)) saved.forEach((id) => state.reviewed.add(id));
    }} catch (_) {{}}
    const saveReviewed = () => {{ try {{ localStorage.setItem(STORAGE_KEY, JSON.stringify([...state.reviewed])); }} catch (_) {{}} }};
    const esc = (s) => String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
    const scopedItems = () => (DATA.items || []).filter((item) => {{
      if (state.scopeType === "project" && item.project !== state.scopeValue) return false;
      if (state.scopeType === "group" && item.group_id !== state.scopeValue) return false;
      return true;
    }});
    function renderProjects() {{
      const el = document.getElementById("project-list");
      const groups = new Map();
      for (const p of DATA.projects || []) {{
        if (!groups.has(p.project)) groups.set(p.project, {{ name: p.project, groups: 0, messages: 0, candidates: 0 }});
        const g = groups.get(p.project);
        g.groups += 1; g.messages += p.message_count; g.candidates += p.candidate_count;
      }}
      const out = [
        `<button class="project-btn ${{state.scopeType==="all"?"active":""}}" data-scope-type="all" data-scope-value="all">
          <div class="project-name"><span>全部项目</span><span>${{DATA.total_candidates}}</span></div>
          <div class="project-meta">共 ${{(DATA.projects||[]).length}} 个群 · ${{DATA.total_messages}} 条消息</div>
        </button>`
      ];
      if (groups.size > 1) {{
        out.push(`<div class="project-section-label">按项目聚合 (${{groups.size}})</div>`);
        for (const g of groups.values()) {{
          const active = state.scopeType === "project" && state.scopeValue === g.name;
          out.push(`<button class="project-btn ${{active?"active":""}}" data-scope-type="project" data-scope-value="${{esc(g.name)}}">
            <div class="project-name"><span>${{esc(g.name)}}</span><span>${{g.candidates}}</span></div>
            <div class="project-meta">${{g.groups}} 个群 · ${{g.messages}} 条消息</div>
          </button>`);
        }}
      }}
      out.push(`<div class="project-section-label">按群聊查看 (${{(DATA.projects||[]).length}})</div>`);
      for (const p of DATA.projects || []) {{
        const active = state.scopeType === "group" && state.scopeValue === p.group_id;
        out.push(`<button class="project-btn ${{active?"active":""}}" data-scope-type="group" data-scope-value="${{esc(p.group_id)}}">
          <div class="project-name"><span>${{esc(p.group)}}</span><span>${{p.candidate_count}}</span></div>
          <div class="project-meta">${{esc(p.project)}} · ${{p.message_count}} 条 · 最新 ${{esc(p.latest_text)}}</div>
        </button>`);
      }}
      el.innerHTML = out.join("");
      el.querySelectorAll(".project-btn").forEach((btn) => btn.addEventListener("click", () => {{
        state.scopeType = btn.dataset.scopeType;
        state.scopeValue = btn.dataset.scopeValue;
        renderAll();
      }}));
    }}
    function renderFilters() {{
      const kinds = ["all", "风险或变更候选", "截止候选", "行动候选", "里程碑候选", "pending", "reviewed"];
      const labels = {{ all: "全部", pending: "未复核", reviewed: "已复核" }};
      const scoped = scopedItems();
      const el = document.getElementById("kind-filters");
      el.innerHTML = kinds.map((k) => {{
        const c = k === "all" ? scoped.length
          : k === "pending" ? scoped.filter((x) => !state.reviewed.has(x.uid)).length
          : k === "reviewed" ? scoped.filter((x) => state.reviewed.has(x.uid)).length
          : scoped.filter((x) => x.kind === k).length;
        return `<button class="chip ${{state.kind===k?"active":""}}" data-kind="${{esc(k)}}">${{esc(labels[k]||k)}} (${{c}})</button>`;
      }}).join("");
      el.querySelectorAll(".chip").forEach((btn) => btn.addEventListener("click", () => {{
        state.kind = btn.dataset.kind; renderAll();
      }}));
    }}
    function renderCards() {{
      const q = state.query.trim().toLowerCase();
      const items = scopedItems().filter((item) => {{
        if (state.kind === "pending" && state.reviewed.has(item.uid)) return false;
        if (state.kind === "reviewed" && !state.reviewed.has(item.uid)) return false;
        if (!["all","pending","reviewed"].includes(state.kind) && item.kind !== state.kind) return false;
        if (q && !`${{item.project}} ${{item.group}} ${{item.sender}} ${{item.excerpt}} ${{item.kind}}`.toLowerCase().includes(q)) return false;
        return true;
      }});
      const rev = (DATA.items || []).filter((x) => state.reviewed.has(x.uid)).length;
      document.getElementById("metric-reviewed-sub").textContent = `已复核 ${{rev}} 条 · 待处理 ${{(DATA.items||[]).length - rev}} 条`;
      const el = document.getElementById("cards");
      if (!items.length) {{ el.innerHTML = `<div class="empty">当前筛选条件下没有候选事项。</div>`; return; }}
      el.innerHTML = items.map((item) => {{
        const done = state.reviewed.has(item.uid);
        const cls = KIND_CLASS[item.kind] || "tag-milestone";
        return `<article class="card ${{done?"reviewed":""}}">
          <div class="card-head">
            <div class="card-tags">
              <span class="tag ${{cls}}">${{esc(item.kind)}}</span>
              <span class="meta-inline">${{esc(item.project)}} · ${{esc(item.group)}}</span>
            </div>
            <span class="meta-inline">${{esc(item.sent_at_text)}}</span>
          </div>
          <div class="card-body">${{esc(item.excerpt)}}</div>
          <div class="card-foot">
            <span>发言人：${{esc(item.sender)}} · 来源：${{esc(item.source)}} #${{esc(item.message_id)}}</span>
            <div class="card-actions">
              <button class="btn-ghost copy-btn" data-copy="${{esc(`[${{item.group}}] ${{item.sent_at_text}} ${{item.sender}}: ${{item.excerpt}}`)}}">复制原文</button>
              <button class="btn-ghost review-btn ${{done?"done":""}}" data-uid="${{esc(item.uid)}}">${{done?"已复核":"标为已复核"}}</button>
            </div>
          </div>
        </article>`;
      }}).join("");
      el.querySelectorAll(".review-btn").forEach((b) => b.addEventListener("click", () => {{
        const id = b.dataset.uid;
        state.reviewed.has(id) ? state.reviewed.delete(id) : state.reviewed.add(id);
        saveReviewed(); renderAll();
      }}));
      el.querySelectorAll(".copy-btn").forEach((b) => b.addEventListener("click", async () => {{
        try {{ await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "已复制"; setTimeout(() => b.textContent = "复制原文", 1200); }} catch (_) {{}}
      }}));
    }}
    function renderAll() {{ renderProjects(); renderFilters(); renderCards(); }}
    document.getElementById("search-input").addEventListener("input", (e) => {{ state.query = e.target.value; renderCards(); }});
    renderAll();
  </script>
</body>
</html>
"""
