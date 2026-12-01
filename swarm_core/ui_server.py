"""Zero-dependency deterministic HTTP dashboard for Grok Swarm.

Implements Antigravity's 4-tab live interface without spending a single model token:
- Overview (objectives, member progress, Screenshot Progress Reel)
- Board (live feed, #seq jump links, channel & member filters)
- Members (live status, 4 cursors, one-click Hot Model Switcher & Preset Switcher)
- Graph (SVG mention topology weighted by post count + timeline replay slider)
"""

from __future__ import annotations

import json
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

from .board import BoardError, SwarmBoard
from .view import build_view

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Grok Swarm — Live Blackboard</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --border: #30363d; --text: #e6edf3;
    --muted: #8b949e; --accent: #58a6ff; --green: #3fb950; --yellow: #d29922;
    --red: #f85149; --purple: #bc8cff;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; align-items: center; justify-content: space-between; padding: 12px 20px; border-bottom: 1px solid var(--border); background: var(--panel); gap: 12px; flex-wrap: wrap; }
  .title-wrap { display: flex; align-items: center; gap: 10px; }
  .live-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); }
  .badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); }
  .badge.working { color: var(--green); border-color: var(--green); }
  .badge.waiting { color: var(--accent); border-color: var(--accent); }
  .badge.paused_quota { color: var(--yellow); border-color: var(--yellow); }
  .badge.killed { color: var(--red); border-color: var(--red); }
  nav { display: flex; gap: 6px; padding: 10px 20px; border-bottom: 1px solid var(--border); background: #10151c; }
  nav button { background: transparent; color: var(--muted); border: 1px solid transparent; padding: 6px 14px; border-radius: 6px; cursor: pointer; font-size: 13px; }
  nav button.active { background: var(--panel); color: var(--text); border-color: var(--border); }
  main { padding: 18px 20px; max-width: 1400px; margin: 0 auto; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 12px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }
  .card h3 { margin: 0 0 8px 0; font-size: 14px; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .muted { color: var(--muted); font-size: 12px; }
  .post { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; margin-bottom: 10px; }
  .post-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; font-size: 12px; color: var(--muted); flex-wrap: wrap; }
  .seq-pill { background: #1f2937; color: var(--accent); border-radius: 4px; padding: 1px 6px; font-family: ui-monospace, monospace; cursor: pointer; border: none; font-size: 12px; }
  .post-body { white-space: pre-wrap; font-size: 13px; line-height: 1.5; word-break: break-word; }
  .controls { display: flex; gap: 10px; align-items: center; margin-bottom: 14px; flex-wrap: wrap; }
  select, input, button.action { background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px; font-size: 13px; }
  button.action { background: #21262d; cursor: pointer; }
  button.action:hover { border-color: var(--accent); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  th { color: var(--muted); font-weight: 500; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .hidden { display: none; }
  svg { width: 100%; height: 480px; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; }
  .toast { position: fixed; bottom: 16px; right: 16px; background: #1f6feb; color: #fff; padding: 8px 14px; border-radius: 6px; font-size: 13px; display: none; }
</style>
</head>
<body>
<header>
  <div class="title-wrap">
    <span class="live-dot" id="liveDot"></span>
    <strong id="swarmTitle">Loading swarm...</strong>
    <span class="badge" id="swarmStatus">-</span>
    <span class="badge" id="swarmCounts">-</span>
  </div>
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
    <span class="muted">Preset:</span>
    <select id="presetSelect"></select>
    <button class="action" id="applyPresetBtn">Switch Swarm Preset</button>
  </div>
</header>
<nav>
  <button data-tab="overview" class="active">Overview</button>
  <button data-tab="board">Board</button>
  <button data-tab="members">Members & Models</button>
  <button data-tab="graph">Graph</button>
</nav>
<main>
  <section id="tab-overview">
    <div id="objectivesBox" style="margin-bottom:14px;"></div>
    <div class="grid" id="overviewCards"></div>
    <div id="reelBox" style="margin-top:16px;"></div>
  </section>

  <section id="tab-board" class="hidden">
    <div class="controls">
      <select id="filterChannel"><option value="">All channels</option></select>
      <select id="filterMember"><option value="">All members</option></select>
      <input id="searchPosts" placeholder="Search posts..." style="min-width:220px;" />
      <label class="muted"><input type="checkbox" id="followToggle" checked /> Follow</label>
    </div>
    <div id="postsFeed"></div>
  </section>

  <section id="tab-members" class="hidden">
    <div class="card">
      <table>
        <thead>
          <tr>
            <th>Member</th><th>Role</th><th>Tier</th><th>State</th><th>Model (Applied → Desired)</th>
            <th>Effort</th><th>Workspace</th><th>Cursors</th><th>Hot Switch / Tier</th>
          </tr>
        </thead>
        <tbody id="membersTbody"></tbody>
      </table>
    </div>
  </section>

  <section id="tab-graph" class="hidden">
    <div class="controls">
      <span class="muted">Replay up to post:</span>
      <input type="range" id="replaySlider" min="0" max="0" value="0" style="width:260px;" />
      <span class="mono" id="replayLabel">Live</span>
      <button class="action" id="replayLiveBtn">Live</button>
    </div>
    <svg id="graphSvg" viewBox="0 0 900 480"></svg>
  </section>
</main>
<div class="toast" id="toast"></div>
<script>
let STATE = null;
let ACTIVE_TAB = "overview";
let REPLAY_MAX = null;

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => { el.style.display = "none"; }, 2600);
}

document.querySelectorAll("nav button").forEach(btn => {
  btn.addEventListener("click", () => {
    ACTIVE_TAB = btn.dataset.tab;
    document.querySelectorAll("nav button").forEach(b => b.classList.toggle("active", b === btn));
    ["overview", "board", "members", "graph"].forEach(t => {
      document.getElementById("tab-" + t).classList.toggle("hidden", t !== ACTIVE_TAB);
    });
    render();
  });
});

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function formatPostText(text) {
  return esc(text).replace(/#(\d+)\b/g, '<button class="seq-pill" onclick="jumpSeq($1)">#$1</button>');
}

window.jumpSeq = function(seq) {
  document.querySelector('nav button[data-tab="board"]').click();
  const el = document.getElementById("post-" + seq);
  if (el) { el.scrollIntoView({behavior: "smooth", block: "center"}); el.style.borderColor = "#58a6ff"; }
};

async function apiPost(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "request failed");
  return data;
}

document.getElementById("applyPresetBtn").addEventListener("click", async () => {
  const preset = document.getElementById("presetSelect").value;
  if (!preset) return;
  try {
    await apiPost("/api/switch-model", {target: "@all", preset, reason: "ui-preset-switch"});
    toast("Switched swarm preset to " + preset);
    fetchState();
  } catch (e) { toast("Error: " + e.message); }
});

document.getElementById("replaySlider").addEventListener("input", e => {
  REPLAY_MAX = parseInt(e.target.value, 10);
  renderGraph();
});
document.getElementById("replayLiveBtn").addEventListener("click", () => {
  REPLAY_MAX = null;
  renderGraph();
});
["filterChannel", "filterMember", "searchPosts"].forEach(id => {
  document.getElementById(id).addEventListener("input", renderBoard);
});

function renderHeader() {
  const sw = STATE.swarm;
  const c = STATE.counts;
  document.getElementById("swarmTitle").textContent = sw.title + " (" + sw.swarm_id + ")";
  const st = document.getElementById("swarmStatus");
  st.textContent = sw.status;
  st.className = "badge " + (sw.status === "active" ? "working" : "waiting");
  document.getElementById("swarmCounts").textContent =
    `${c.working} working · ${c.waiting} waiting · ${c.paused_quota} paused · ${STATE.post_count} posts`;
  document.getElementById("liveDot").style.background = sw.status === "active" ? "var(--green)" : "var(--accent)";

  const ps = document.getElementById("presetSelect");
  const presets = Object.keys((STATE.catalog && STATE.catalog.presets) || {});
  if (ps.options.length !== presets.length) {
    ps.innerHTML = presets.map(p => `<option value="${esc(p)}">${esc(p)}</option>`).join("");
  }
  if (sw.preset && ps.value !== sw.preset) ps.value = sw.preset;
}

function renderOverview() {
  const ov = STATE.overview;
  const objBox = document.getElementById("objectivesBox");
  if (ov.objectives && ov.objectives.length) {
    objBox.innerHTML = `<div class="card"><h3>Plan Objectives</h3><ul>${ov.objectives.map(o => `<li>${esc(typeof o === 'string' ? o : JSON.stringify(o))}</li>`).join("")}</ul></div>`;
  } else {
    objBox.innerHTML = "";
  }
  const cards = document.getElementById("overviewCards");
  cards.innerHTML = ov.member_progress.map(m => `
    <div class="card">
      <h3>
        <span>${m.role === 'coordinator' ? '👑' : '🐝'} @${esc(m.name)}</span>
        <span class="badge ${esc(m.status)}">${esc(m.status)}</span>
      </h3>
      <div class="muted mono">${esc(m.role)} · ${esc(m.model || '-')}${m.effort ? ' ['+esc(m.effort)+']' : ''}</div>
      ${m.task ? `<div style="margin-top:6px;font-size:13px;">${esc(m.task)}</div>` : ''}
      ${m.current_tool ? `<div class="muted" style="margin-top:6px;color:var(--green);">▶ ${esc(m.current_tool)}</div>` : ''}
      ${m.latest_excerpt ? `<div class="muted" style="margin-top:8px;">#${m.latest_post_seq}: ${esc(m.latest_excerpt)}</div>` : ''}
    </div>
  `).join("");

  const reel = ov.reel && ov.reel.frames || [];
  const reelBox = document.getElementById("reelBox");
  if (reel.length) {
    reelBox.innerHTML = `<div class="card"><h3>Progress Reel (${reel.length} screenshots)</h3>` +
      reel.map(f => `<div class="muted mono">#${f.seq} @${esc(f.agent)}: ${esc(f.path)} — ${esc(f.caption)}</div>`).join("") + `</div>`;
  } else {
    reelBox.innerHTML = "";
  }
}

function renderBoard() {
  const chSel = document.getElementById("filterChannel");
  const curCh = chSel.value;
  const chs = (STATE.channels || []).map(c => c.channel);
  chSel.innerHTML = `<option value="">All channels</option>` + chs.map(c => `<option value="${esc(c)}">#${esc(c)}</option>`).join("");
  chSel.value = curCh;

  const mSel = document.getElementById("filterMember");
  const curM = mSel.value;
  mSel.innerHTML = `<option value="">All members</option>` + STATE.members.map(m => `<option value="${esc(m.name)}">@${esc(m.name)}</option>`).join("");
  mSel.value = curM;

  const q = document.getElementById("searchPosts").value.trim().toLowerCase();
  const filtered = STATE.posts.filter(p => {
    if (curCh && p.channel !== curCh) return false;
    if (curM && p.agent !== curM && !(p.mentions || []).includes(curM)) return false;
    if (q && !(p.text || "").toLowerCase().includes(q)) return false;
    return true;
  });

  const feed = document.getElementById("postsFeed");
  feed.innerHTML = filtered.map(p => `
    <div class="post" id="post-${p.seq}">
      <div class="post-head">
        <span class="seq-pill">#${p.seq}</span>
        <strong>@${esc(p.agent)}</strong>
        <span class="badge">#${esc(p.channel || 'main')}</span>
        ${(p.mentions || []).length ? `<span>→ ${p.mentions.map(x => '@'+esc(x)).join(', ')}</span>` : ''}
        <span style="margin-left:auto;">${esc(p.time || '')}</span>
      </div>
      <div class="post-body">${formatPostText(p.text || '')}</div>
    </div>
  `).join("") || `<div class="muted">No matching posts yet.</div>`;
}

function renderMembers() {
  const models = (STATE.catalog && STATE.catalog.all_models) || [];
  const tbody = document.getElementById("membersTbody");
  tbody.innerHTML = STATE.members.map(m => {
    const modelDisp = m.applied_model && m.applied_model !== m.desired_model
      ? `${esc(m.applied_model)} → <strong>${esc(m.desired_model)}</strong>`
      : `<strong>${esc(m.desired_model || '-')}</strong>`;
    const opts = models.map(id => `<option value="${esc(id)}" ${id === m.desired_model ? 'selected' : ''}>${esc(id)}</option>`).join("");
    const tiers = ["L1", "L2", "L3", "L4"];
    const tierOpts = `<option value="">Tier…</option>` + tiers.map(t => `<option value="${t}" ${t === m.difficulty ? 'selected' : ''}>${t}</option>`).join("");
    const switchHtml = m.killed ? `<span class="muted">retired</span>` : `
      <div style="display:flex;gap:4px;flex-wrap:wrap;">
        <select id="tsel-${esc(m.name)}" onchange="switchMemberTier('${esc(m.name)}')">${tierOpts}</select>
        <select id="msel-${esc(m.name)}">${opts}</select>
        <button class="action" onclick="switchMemberModel('${esc(m.name)}')">Apply</button>
      </div>`;
    return `
      <tr>
        <td class="mono"><strong>@${esc(m.name)}</strong>${m.fork_from ? `<div class="muted">fork:${esc(m.fork_from)}</div>` : ''}</td>
        <td>${esc(m.role)}</td>
        <td class="mono"><span class="badge">${esc(m.difficulty || '-')}</span></td>
        <td><span class="badge ${esc(m.status)}">${esc(m.status)}</span>${m.last_error ? `<div class="muted" style="color:var(--red);">${esc(m.last_error)}</div>`:''}</td>
        <td class="mono">${modelDisp}</td>
        <td class="mono">${esc(m.desired_effort || 'default')}</td>
        <td class="mono">${esc(m.workspace_mode)}${m.worktree_branch ? '<div class="muted">'+esc(m.worktree_branch)+'</div>':''}</td>
        <td class="mono">r:${m.last_read_seq} w:${m.wait_since} n:${m.last_nudged_seq} b:${m.last_park_blocked_seq}</td>
        <td>${switchHtml}</td>
      </tr>`;
  }).join("");
}

window.switchMemberTier = async function(name) {
  const sel = document.getElementById("tsel-" + name);
  if (!sel || !sel.value) return;
  try {
    await apiPost("/api/switch-model", {target: name, difficulty: sel.value, reason: "ui-tier-switch"});
    toast(`Switched @${name} to tier ${sel.value}`);
    fetchState();
  } catch (e) { toast("Error: " + e.message); }
};

window.switchMemberModel = async function(name) {
  const sel = document.getElementById("msel-" + name);
  if (!sel) return;
  try {
    await apiPost("/api/switch-model", {target: name, model: sel.value, reason: "ui-member-switch"});
    toast(`Switched @${name} -> ${sel.value}`);
    fetchState();
  } catch (e) { toast("Error: " + e.message); }
};

function renderGraph() {
  const svg = document.getElementById("graphSvg");
  const slider = document.getElementById("replaySlider");
  const maxSeq = STATE.latest_seq || 0;
  slider.max = maxSeq;
  const cutoff = REPLAY_MAX === null ? maxSeq : Math.min(REPLAY_MAX, maxSeq);
  if (REPLAY_MAX === null) slider.value = maxSeq;
  document.getElementById("replayLabel").textContent = REPLAY_MAX === null ? `Live (#${maxSeq})` : `Up to #${cutoff}`;

  const nodes = STATE.graph.nodes || [];
  const cx = 450, cy = 240, r = 175;
  const pos = {};
  nodes.forEach((n, i) => {
    if (n.id === "coordinator") { pos[n.id] = {x: cx, y: cy}; return; }
    const others = nodes.filter(x => x.id !== "coordinator");
    const idx = others.findIndex(x => x.id === n.id);
    const angle = (2 * Math.PI * idx) / Math.max(1, others.length) - Math.PI / 2;
    pos[n.id] = {x: cx + r * Math.cos(angle), y: cy + r * Math.sin(angle)};
  });

  const edgeCounts = {};
  STATE.posts.forEach(p => {
    if (p.seq > cutoff) return;
    (p.mentions || []).forEach(dst => {
      const k = p.agent + "->" + dst;
      edgeCounts[k] = (edgeCounts[k] || 0) + 1;
    });
  });

  let html = `<defs><marker id="arrow" viewBox="0 0 10 10" refX="26" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#58a6ff"/></marker></defs>`;
  Object.entries(edgeCounts).forEach(([k, cnt]) => {
    const [src, dst] = k.split("->");
    if (!pos[src] || !pos[dst]) return;
    const sw = Math.min(6, 1 + cnt);
    html += `<line x1="${pos[src].x}" y1="${pos[src].y}" x2="${pos[dst].x}" y2="${pos[dst].y}" stroke="#58a6ff" stroke-opacity="0.7" stroke-width="${sw}" marker-end="url(#arrow)" />`;
  });
  nodes.forEach(n => {
    const p = pos[n.id];
    const fill = n.status === "working" ? "#238636" : n.status === "paused_quota" ? "#9e6a03" : n.status === "killed" ? "#da3633" : "#1f6feb";
    html += `<g transform="translate(${p.x},${p.y})">
      <circle r="24" fill="${fill}" stroke="#e6edf3" stroke-width="1.5" />
      <text text-anchor="middle" dy="4" fill="#fff" font-size="11" font-weight="600">@${esc(n.id).slice(0,10)}</text>
      <text text-anchor="middle" dy="38" fill="#8b949e" font-size="10">${esc(n.model || '')}</text>
    </g>`;
  });
  svg.innerHTML = html;
}

function render() {
  if (!STATE) return;
  renderHeader();
  if (ACTIVE_TAB === "overview") renderOverview();
  if (ACTIVE_TAB === "board") renderBoard();
  if (ACTIVE_TAB === "members") renderMembers();
  if (ACTIVE_TAB === "graph") renderGraph();
}

async function fetchState() {
  try {
    const res = await fetch("/api/view?catalog=1");
    STATE = await res.json();
    render();
  } catch (e) {}
}

fetchState();
setInterval(fetchState, 2000);
</script>
</body>
</html>
"""


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class SwarmUIServer:
    """Loopback HTTP server exposing deterministic Swarm Live UI + management JSON API."""

    def __init__(
        self,
        board: SwarmBoard,
        *,
        on_wake_member: Optional[Callable[[str], None]] = None,
        port: int = 0,
    ) -> None:
        self.board = board
        self.on_wake_member = on_wake_member
        self.port = port or _pick_free_port()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        if self._server is not None:
            return self.url

        board = self.board
        on_wake = self.on_wake_member

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 256 * 1024)) if length > 0 else b"{}"
                return json.loads(raw.decode("utf-8") or "{}")

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path in ("/", "/index.html"):
                    body = DASHBOARD_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif parsed.path == "/api/view":
                    include_catalog = "catalog=1" in (parsed.query or "")
                    self._send_json(HTTPStatus.OK, build_view(board, include_catalog=include_catalog))
                elif parsed.path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"ok": True, "swarm_id": board.read_swarm().get("swarm_id")})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                try:
                    data = self._read_json_body()
                    if parsed.path == "/api/switch-model":
                        if data.get("escalate") and data.get("target"):
                            esc = board.escalate_member(
                                str(data["target"]).lstrip("@"),
                                to_difficulty=data.get("difficulty"),
                                reason=str(data.get("reason") or "ui-escalate"),
                            )
                            res = {"escalated": esc}
                        else:
                            res = board.switch_model(
                                target=str(data.get("target") or "@all"),
                                model=data.get("model"),
                                effort=data.get("effort"),
                                preset=data.get("preset"),
                                difficulty=data.get("difficulty"),
                                reason=str(data.get("reason") or "ui"),
                                resume_paused=bool(data.get("resume_paused", True)),
                            )
                            if on_wake:
                                for ch in res.get("changed", []):
                                    if ch.get("resumed_from_quota"):
                                        on_wake(ch["member"])
                        self._send_json(HTTPStatus.OK, res)
                    elif parsed.path == "/api/post":
                        entry = board.post(
                            agent=str(data.get("agent") or "coordinator"),
                            text=str(data.get("text") or ""),
                            channel=str(data.get("channel") or "main"),
                        )
                        self._send_json(HTTPStatus.OK, entry)
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                except (BoardError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="swarm-ui-server")
        self._thread.start()
        self.board.update_swarm(ui_url=self.url, ui_port=self.port)
        return self.url

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
