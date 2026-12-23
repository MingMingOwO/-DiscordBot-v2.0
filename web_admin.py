import csv
import io
import json
import os
import re
import secrets
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import Environment, select_autoescape
from starlette.middleware.sessions import SessionMiddleware

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import (  # noqa: E402
    enqueue_task,
    get_db,
    get_guild_settings,
    init_db,
    log_operation,
    update_guild_settings,
)

ENV_PATH = BASE_DIR / ".env"
load_dotenv(dotenv_path=ENV_PATH)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "http://127.0.0.1:8000/auth/callback").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET") or secrets.token_hex(32)
DISCORD_API_BASE = "https://discord.com/api/v10"
OAUTH_ENABLED = bool(DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET)

_guild_cache: dict[str, Any] = {"ts": 0.0, "data": []}
_detail_cache: dict[int, dict[str, Any]] = {}
CACHE_TTL_SEC = 45.0

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
jinja_env = Environment(autoescape=select_autoescape(["html", "xml"]))


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if not OAUTH_ENABLED:
        print("⚠️ [開發模式] 未設定 DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET，目前以本機免登入模式啟動。")
    yield


app = FastAPI(title="Discord Bot 網站管理控制中心 v2.0", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax", https_only=False)


# ================= 安全與格式輔助 =================
def sanitize_hex(val: Optional[str], fallback: str) -> str:
    if val and HEX_COLOR_RE.match(val.strip()):
        return val.strip().upper()
    return fallback


def parse_optional_int(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    cleaned = val.strip()
    return int(cleaned) if cleaned.isdigit() else None


def csv_safe(val: Any) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def current_operator_name(request: Request) -> str:
    user = request.session.get("user")
    if user:
        return f"{user['username']} (Web)"
    return "Web Admin (本機開發)"


def check_guild_access(request: Request, guild_id: int) -> bool:
    if not OAUTH_ENABLED:
        return True
    user = request.session.get("user")
    allowed = request.session.get("admin_guild_ids", [])
    return bool(user and str(guild_id) in allowed)


def require_auth_redirect(request: Request) -> Optional[RedirectResponse]:
    if OAUTH_ENABLED and not request.session.get("user"):
        return RedirectResponse(url="/login", status_code=303)
    return None


def redirect_with_msg(guild_id: int, tab: str, msg: str, level: str = "success") -> RedirectResponse:
    params = urlencode({"guild_id": guild_id, "tab": tab, "msg": msg, "level": level})
    return RedirectResponse(url=f"/?{params}", status_code=303)


# ================= Discord REST API（含快取） =================
async def fetch_bot_guilds(force: bool = False) -> list[dict]:
    now = time.monotonic()
    if not force and _guild_cache["data"] and now - _guild_cache["ts"] < CACHE_TTL_SEC:
        return _guild_cache["data"]
    if not DISCORD_TOKEN:
        return []
    headers = {"Authorization": f"Bot {DISCORD_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{DISCORD_API_BASE}/users/@me/guilds", headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    _guild_cache["data"] = data
                    _guild_cache["ts"] = now
                    return data
    except Exception:
        pass
    return _guild_cache["data"] or []


async def fetch_guild_resources(guild_id: int, force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    cached = _detail_cache.get(guild_id)
    if not force and cached and now - cached["ts"] < CACHE_TTL_SEC:
        return cached["data"]

    result = {
        "text_channels": [],
        "voice_channels": [],
        "categories": [],
        "roles": [],
        "member_count": 0,
    }
    if not DISCORD_TOKEN or not guild_id:
        return result

    headers = {"Authorization": f"Bot {DISCORD_TOKEN}"}
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{DISCORD_API_BASE}/guilds/{guild_id}/channels", headers=headers) as resp:
                if resp.status == 200:
                    channels = await resp.json()
                    channels.sort(key=lambda c: c.get("position", 0))
                    result["text_channels"] = [c for c in channels if c.get("type") == 0]
                    result["voice_channels"] = [c for c in channels if c.get("type") == 2]
                    result["categories"] = [c for c in channels if c.get("type") == 4]
            async with session.get(f"{DISCORD_API_BASE}/guilds/{guild_id}/roles", headers=headers) as resp:
                if resp.status == 200:
                    roles = await resp.json()
                    roles.sort(key=lambda r: r.get("position", 0), reverse=True)
                    result["roles"] = [r for r in roles if r.get("name") != "@everyone" and not r.get("managed")]
            async with session.get(f"{DISCORD_API_BASE}/guilds/{guild_id}?with_counts=true", headers=headers) as resp:
                if resp.status == 200:
                    gdata = await resp.json()
                    result["member_count"] = gdata.get("approximate_member_count", 0)
        _detail_cache[guild_id] = {"ts": now, "data": result}
    except Exception:
        if cached:
            return cached["data"]
    return result


async def get_bot_status() -> dict[str, Any]:
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM bot_heartbeat WHERE id = 1")
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row or not row["last_seen"]:
        return {"online": False, "latency_ms": 0, "bot_name": "尚未連線", "last_seen": "—"}
    try:
        last_dt = datetime.strptime(row["last_seen"], "%Y-%m-%d %H:%M:%S")
        is_online = (datetime.now() - last_dt).total_seconds() <= 45
    except ValueError:
        is_online = False
    return {
        "online": is_online,
        "latency_ms": row["latency_ms"],
        "bot_name": row["bot_name"],
        "last_seen": row["last_seen"],
    }


# ================= Bootstrap 5 + Chart.js 模板 =================
LOGIN_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-Hant" data-bs-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>登入 | Discord Bot 管理控制中心</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css" rel="stylesheet">
  <style>
    body { background: radial-gradient(circle at top, #2b2d31 0%, #111214 70%); min-height: 100vh; display: flex; align-items: center; justify-content: center; }
    .login-card { background: #2b2d31; border: 1px solid #3f4147; border-radius: 16px; max-width: 440px; width: 100%; }
    .btn-discord { background: #5865f2; border: none; color: #fff; font-weight: 600; }
    .btn-discord:hover { background: #4752c4; color: #fff; }
  </style>
</head>
<body>
  <div class="login-card p-5 text-center shadow-lg mx-3">
    <div class="mb-3"><i class="bi bi-robot text-primary" style="font-size: 3.5rem;"></i></div>
    <h3 class="fw-bold mb-2">Bot Web Control Center</h3>
    <p class="text-secondary mb-4">使用 Discord 帳號登入並自動驗證伺服器管理員權限（僅具備 <code>管理伺服器</code> 或 <code>管理者</code> 權限者可操作）。</p>
    {% if err %}
      <div class="alert alert-danger py-2 small">{{ err }}</div>
    {% endif %}
    <a href="/auth/login" class="btn btn-discord btn-lg w-100 py-2">
      <i class="bi bi-discord me-2"></i> 使用 Discord 帳號登入
    </a>
  </div>
</body>
</html>
"""

DASHBOARD_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="zh-Hant" data-bs-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Discord Bot 網站管理控制中心 v2.0</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css" rel="stylesheet">
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    body { background-color: #1e1f22; color: #f2f3f5; }
    .navbar { background-color: #111214; border-bottom: 1px solid #2b2d31; }
    .card { background-color: #2b2d31; border: 1px solid #383a40; border-radius: 12px; }
    .card-header { background-color: rgba(0, 0, 0, 0.2); border-bottom: 1px solid #383a40; font-weight: 600; }
    .form-control, .form-select { background-color: #1e1f22; border-color: #3f4147; color: #f2f3f5; }
    .form-control:focus, .form-select:focus { background-color: #1e1f22; border-color: #5865f2; box-shadow: 0 0 0 0.2rem rgba(88,101,242,.25); color: #fff; }
    .btn-discord { background-color: #5865f2; border-color: #5865f2; color: #fff; font-weight: 500; }
    .btn-discord:hover { background-color: #4752c4; border-color: #4752c4; color: #fff; }
    .nav-pills .nav-link { color: #b5bac1; border-radius: 8px; padding: 0.55rem 0.95rem; font-weight: 500; white-space: nowrap; }
    .nav-pills .nav-link:hover { color: #fff; background-color: rgba(255,255,255,0.06); }
    .nav-pills .nav-link.active { background-color: #5865f2; color: #fff; }
    .kpi-card { background: linear-gradient(145deg, #2b2d31, #232428); border: 1px solid #383a40; border-radius: 12px; padding: 1.15rem; }
    .status-dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
    .status-online { background-color: #23a559; box-shadow: 0 0 8px #23a559; }
    .status-offline { background-color: #da373c; box-shadow: 0 0 8px #da373c; }
    .discord-embed-preview { background-color: #313338; border-radius: 6px; padding: 14px 16px; border-left: 4px solid #57F287; font-size: 0.93rem; }
    .transcript-box { background-color: #111214; border: 1px solid #383a40; border-radius: 8px; padding: 14px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; white-space: pre-wrap; max-height: 60vh; overflow-y: auto; }
  </style>
</head>
<body>

<nav class="navbar navbar-expand-lg sticky-top py-2">
  <div class="container-fluid px-4">
    <a class="navbar-brand d-flex align-items-center gap-2 fw-bold" href="/">
      <i class="bi bi-robot text-primary fs-4"></i>
      <span>Bot Control Center <span class="badge bg-primary-subtle text-primary small">v2.0</span></span>
    </a>

    <div class="d-flex flex-wrap align-items-center gap-3 ms-auto">
      <div class="d-flex align-items-center gap-2 px-3 py-1 rounded-pill bg-dark border border-secondary-subtle small" title="最後心跳：{{ bot_status.last_seen }}">
        <span class="status-dot {% if bot_status.online %}status-online{% else %}status-offline{% endif %}"></span>
        {% if bot_status.online %}
          <span>在線中 <span class="text-secondary">({{ bot_status.latency_ms }} ms)</span></span>
        {% else %}
          <span class="text-danger">機器人離線</span>
        {% endif %}
      </div>

      {% if selected_guild_id %}
      <form method="get" action="/" class="d-flex align-items-center gap-2">
        <input type="hidden" name="tab" value="{{ active_tab }}">
        <select name="guild_id" class="form-select form-select-sm" style="min-width: 210px;" onchange="this.form.submit()">
          {% for g in guilds %}
            <option value="{{ g.id }}" {% if g.id|string == selected_guild_id|string %}selected{% endif %}>{{ g.name }}</option>
          {% endfor %}
        </select>
      </form>
      <form method="post" action="/refresh-cache">
        <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
        <input type="hidden" name="tab" value="{{ active_tab }}">
        <button type="submit" class="btn btn-sm btn-outline-secondary" title="重新從 Discord 同步頻道與身分組">
          <i class="bi bi-arrow-clockwise"></i>
        </button>
      </form>
      {% endif %}

      {% if user %}
        <div class="d-flex align-items-center gap-2 small">
          <span class="text-info fw-semibold"><i class="bi bi-person-circle me-1"></i>{{ user.username }}</span>
          <form method="post" action="/auth/logout" class="m-0">
            <button type="submit" class="btn btn-sm btn-outline-danger">登出</button>
          </form>
        </div>
      {% endif %}
    </div>
  </div>
</nav>

<div class="container-fluid px-4 my-4">
  {% if not oauth_enabled %}
    <div class="alert alert-warning py-2 small d-flex align-items-center gap-2">
      <i class="bi bi-shield-exclamation fs-5"></i>
      <div><strong>本機開發模式：</strong>尚未在 <code>.env</code> 設定 <code>DISCORD_CLIENT_ID</code> 與 <code>DISCORD_CLIENT_SECRET</code>，目前免登入即可管理。正式展示或對外開放前建議啟用 Discord OAuth2 權限驗證。</div>
    </div>
  {% endif %}

  {% if msg %}
    <div class="alert alert-{{ level }} alert-dismissible fade show d-flex align-items-center" role="alert">
      <i class="bi bi-check-circle-fill me-2"></i>
      <div>{{ msg }}</div>
      <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
    </div>
  {% endif %}

  {% if not selected_guild_id %}
    <div class="card p-5 text-center my-5">
      <h4 class="mb-2">找不到可管理的 Discord 伺服器</h4>
      <p class="text-secondary mb-0">請確認機器人已加入伺服器、<code>.env</code> 中的 <code>DISCORD_TOKEN</code> 正確，且你的帳號具備管理員權限。</p>
    </div>
  {% else %}

    <div class="bg-dark p-2 rounded-3 border border-secondary-subtle mb-4 overflow-auto">
      <ul class="nav nav-pills flex-nowrap gap-1">
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'overview' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=overview">
            <i class="bi bi-speedometer2 me-1"></i>總覽與統計
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'welcome' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=welcome">
            <i class="bi bi-door-open me-1"></i>進入退出與歡迎
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'ai' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=ai">
            <i class="bi bi-stars me-1"></i>AI 聊天設定
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'voice' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=voice">
            <i class="bi bi-mic-fill me-1"></i>語音與遠端工具
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'feedback' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=feedback">
            <i class="bi bi-clipboard-data me-1"></i>回饋單整理
            <span class="badge bg-warning text-dark ms-1">{{ stats.pending_feedbacks }}</span>
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'tickets' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=tickets">
            <i class="bi bi-ticket-perforated me-1"></i>工單歸檔
            <span class="badge bg-info text-dark ms-1">{{ stats.open_tickets }}</span>
          </a>
        </li>
        <li class="nav-item">
          <a class="nav-link {% if active_tab == 'logs' %}active{% endif %}" href="/?guild_id={{ selected_guild_id }}&tab=logs">
            <i class="bi bi-journal-text me-1"></i>操作 Log 表
          </a>
        </li>
      </ul>
    </div>

    {% if active_tab == 'overview' %}
      <div class="row g-3 mb-4">
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">伺服器成員</div><div class="fs-3 fw-bold">{{ member_count }}</div></div>
        </div>
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">開啟中工單</div><div class="fs-3 fw-bold text-info">{{ stats.open_tickets }}</div></div>
        </div>
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">待處理回饋</div><div class="fs-3 fw-bold text-warning">{{ stats.pending_feedbacks }}</div></div>
        </div>
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">活躍動態語音房</div><div class="fs-3 fw-bold text-success">{{ stats.active_vcs }}</div></div>
        </div>
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">AI 對話累計</div><div class="fs-3 fw-bold text-primary">{{ stats.ai_calls }}</div></div>
        </div>
        <div class="col-6 col-md-4 col-xl-2">
          <div class="kpi-card"><div class="text-secondary small">系統操作紀錄</div><div class="fs-3 fw-bold">{{ stats.total_logs }}</div></div>
        </div>
      </div>

      <div class="row g-4 mb-4">
        <div class="col-lg-6">
          <div class="card h-100">
            <div class="card-header py-3"><i class="bi bi-graph-up text-primary me-2"></i>近 7 天 AI 對話與系統操作趨勢</div>
            <div class="card-body"><canvas id="trendChart" height="140"></canvas></div>
          </div>
        </div>
        <div class="col-lg-3">
          <div class="card h-100">
            <div class="card-header py-3"><i class="bi bi-pie-chart text-info me-2"></i>回饋類別分布</div>
            <div class="card-body d-flex align-items-center justify-content-center"><canvas id="catChart"></canvas></div>
          </div>
        </div>
        <div class="col-lg-3">
          <div class="card h-100">
            <div class="card-header py-3"><i class="bi bi-bar-chart text-success me-2"></i>回饋處理狀態</div>
            <div class="card-body"><canvas id="statusChart" height="220"></canvas></div>
          </div>
        </div>
      </div>

      <div class="row g-4">
        <div class="col-lg-8">
          <div class="card">
            <div class="card-header py-3 d-flex justify-content-between align-items-center">
              <span><i class="bi bi-clock-history me-2"></i>最新 6 筆系統操作</span>
              <a href="/?guild_id={{ selected_guild_id }}&tab=logs" class="btn btn-sm btn-outline-secondary">查看全部</a>
            </div>
            <div class="table-responsive">
              <table class="table table-dark table-hover mb-0 align-middle">
                <thead class="small text-secondary"><tr><th class="ps-3">時間</th><th>來源</th><th>操作者</th><th>動作</th><th>內容</th></tr></thead>
                <tbody>
                  {% for log in recent_logs %}
                    <tr>
                      <td class="ps-3 small text-secondary">{{ log.created_at }}</td>
                      <td><span class="badge bg-secondary">{{ log.source }}</span></td>
                      <td class="small fw-semibold">{{ log.operator }}</td>
                      <td class="small text-info">{{ log.action }}</td>
                      <td class="small">{{ log.details }}</td>
                    </tr>
                  {% else %}
                    <tr><td colspan="5" class="text-center text-secondary py-4">尚無紀錄</td></tr>
                  {% endfor %}
                </tbody>
              </table>
            </div>
          </div>
        </div>
        <div class="col-lg-4">
          <div class="card h-100">
            <div class="card-header py-3"><i class="bi bi-terminal me-2"></i>遠端任務佇列狀態（近 5 筆）</div>
            <div class="card-body p-0">
              <ul class="list-group list-group-flush">
                {% for tk in recent_tasks %}
                  <li class="list-group-item bg-transparent border-secondary-subtle d-flex justify-content-between align-items-center small">
                    <div>
                      <div class="fw-semibold">{{ tk.task_type }}</div>
                      <div class="text-secondary">{{ tk.result_msg or '等待機器人領取...' }}</div>
                    </div>
                    <span class="badge {% if tk.status == 'done' %}bg-success{% elif tk.status == 'failed' %}bg-danger{% else %}bg-warning text-dark{% endif %}">{{ tk.status }}</span>
                  </li>
                {% else %}
                  <li class="list-group-item bg-transparent text-secondary text-center py-4 small">尚無遠端任務</li>
                {% endfor %}
              </ul>
            </div>
          </div>
        </div>
      </div>

      <script>
        const chartData = {{ chart_data | tojson }};
        new Chart(document.getElementById("trendChart"), {
          type: "line",
          data: {
            labels: chartData.days,
            datasets: [
              { label: "AI 對話次數", data: chartData.ai_daily, borderColor: "#5865f2", backgroundColor: "rgba(88,101,242,0.18)", fill: true, tension: 0.35 },
              { label: "系統操作紀錄", data: chartData.log_daily, borderColor: "#23a559", backgroundColor: "rgba(35,165,89,0.15)", fill: true, tension: 0.35 }
            ]
          },
          options: { responsive: true, plugins: { legend: { labels: { color: "#dcddde" } } }, scales: { x: { ticks: { color: "#b5bac1" }, grid: { color: "#383a40" } }, y: { beginAtZero: true, ticks: { precision: 0, color: "#b5bac1" }, grid: { color: "#383a40" } } } }
        });
        new Chart(document.getElementById("catChart"), {
          type: "doughnut",
          data: {
            labels: chartData.cat_labels.length ? chartData.cat_labels : ["暫無資料"],
            datasets: [{ data: chartData.cat_values.length ? chartData.cat_values : [1], backgroundColor: ["#5865f2", "#23a559", "#f0b232", "#da373c", "#00b0f4", "#9b59b6"] }]
          },
          options: { plugins: { legend: { position: "bottom", labels: { color: "#dcddde" } } } }
        });
        new Chart(document.getElementById("statusChart"), {
          type: "bar",
          data: {
            labels: ["待處理", "已審閱", "已解決"],
            datasets: [{ label: "回饋數量", data: chartData.status_values, backgroundColor: ["#f0b232", "#00b0f4", "#23a559"], borderRadius: 6 }]
          },
          options: { responsive: true, plugins: { legend: { display: false } }, scales: { x: { ticks: { color: "#b5bac1" } }, y: { beginAtZero: true, ticks: { precision: 0, color: "#b5bac1" }, grid: { color: "#383a40" } } } }
        });
      </script>
    {% endif %}

    {% if active_tab == 'welcome' %}
      <form method="post" action="/save-welcome">
        <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
        <div class="row g-4">
          <div class="col-lg-6">
            <div class="card mb-4">
              <div class="card-header d-flex justify-content-between align-items-center py-3">
                <span><i class="bi bi-box-arrow-in-right text-success me-2"></i>新成員進入歡迎設定</span>
                <div class="form-check form-switch m-0">
                  <input class="form-check-input" type="checkbox" name="welcome_enabled" value="1" {% if settings.welcome_enabled %}checked{% endif %}>
                  <label class="form-check-label small">啟用</label>
                </div>
              </div>
              <div class="card-body">
                <div class="row g-3 mb-3">
                  <div class="col-md-8">
                    <label class="form-label">指定進入歡迎頻道</label>
                    <select name="welcome_channel_id" class="form-select">
                      <option value="">（未指定）</option>
                      {% for ch in resources.text_channels %}
                        <option value="{{ ch.id }}" {% if settings.welcome_channel_id|string == ch.id|string %}selected{% endif %}># {{ ch.name }}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div class="col-md-4">
                    <label class="form-label">卡片邊條顏色</label>
                    <input type="color" id="welcome_color" name="welcome_color" class="form-control form-control-color w-100" value="{{ settings.welcome_color }}">
                  </div>
                </div>
                <div class="mb-3">
                  <label class="form-label">歡迎訊息模板 <span class="text-secondary small">（可用變數：<code>{user}</code> 提及、<code>{name}</code> 名字、<code>{server}</code> 伺服器、<code>{count}</code> 人數）</span></label>
                  <textarea id="welcome_msg" name="welcome_msg" rows="2" class="form-control">{{ settings.welcome_msg }}</textarea>
                </div>
                <div class="mb-3">
                  <label class="form-label">新成員自動賦予身分組（Auto-Role，選填）</label>
                  <select name="auto_role_id" class="form-select">
                    <option value="">（不自動賦予）</option>
                    {% for r in resources.roles %}
                      <option value="{{ r.id }}" {% if settings.auto_role_id|string == r.id|string %}selected{% endif %}>@ {{ r.name }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="text-secondary small mb-1">即時預覽：</div>
                <div id="welcomePreview" class="discord-embed-preview">
                  <div class="fw-bold mb-1">👋 新成員加入</div>
                  <div id="welcomePreviewText"></div>
                </div>
              </div>
            </div>
          </div>

          <div class="col-lg-6">
            <div class="card mb-4">
              <div class="card-header d-flex justify-content-between align-items-center py-3">
                <span><i class="bi bi-box-arrow-right text-warning me-2"></i>成員退出再見設定</span>
                <div class="form-check form-switch m-0">
                  <input class="form-check-input" type="checkbox" name="goodbye_enabled" value="1" {% if settings.goodbye_enabled %}checked{% endif %}>
                  <label class="form-check-label small">啟用</label>
                </div>
              </div>
              <div class="card-body">
                <div class="row g-3 mb-3">
                  <div class="col-md-8">
                    <label class="form-label">指定退出再見頻道</label>
                    <select name="goodbye_channel_id" class="form-select">
                      <option value="">（未指定）</option>
                      {% for ch in resources.text_channels %}
                        <option value="{{ ch.id }}" {% if settings.goodbye_channel_id|string == ch.id|string %}selected{% endif %}># {{ ch.name }}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div class="col-md-4">
                    <label class="form-label">卡片邊條顏色</label>
                    <input type="color" id="goodbye_color" name="goodbye_color" class="form-control form-control-color w-100" value="{{ settings.goodbye_color }}">
                  </div>
                </div>
                <div class="mb-3">
                  <label class="form-label">退出訊息模板 <span class="text-secondary small">（可用變數：<code>{name}</code>、<code>{server}</code>、<code>{count}</code>）</span></label>
                  <textarea id="goodbye_msg" name="goodbye_msg" rows="2" class="form-control">{{ settings.goodbye_msg }}</textarea>
                </div>
                <div class="text-secondary small mb-1 mt-4">即時預覽：</div>
                <div id="goodbyePreview" class="discord-embed-preview">
                  <div class="fw-bold mb-1">🚪 成員離開</div>
                  <div id="goodbyePreviewText"></div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <button type="submit" class="btn btn-discord px-4 py-2"><i class="bi bi-save me-1"></i> 儲存歡迎與退出設定</button>
      </form>

      <div class="card mt-4">
        <div class="card-header py-3"><i class="bi bi-send me-2"></i>即時測試通知（透過機器人立即發送預覽卡片至 Discord）</div>
        <div class="card-body d-flex flex-wrap gap-2">
          <form method="post" action="/tasks/test-welcome"><input type="hidden" name="guild_id" value="{{ selected_guild_id }}"><button class="btn btn-outline-success"><i class="bi bi-play-fill me-1"></i>發送測試歡迎卡片</button></form>
          <form method="post" action="/tasks/test-goodbye"><input type="hidden" name="guild_id" value="{{ selected_guild_id }}"><button class="btn btn-outline-warning"><i class="bi bi-play-fill me-1"></i>發送測試退出卡片</button></form>
        </div>
      </div>

      <script>
        const guildName = {{ selected_guild_name | tojson }};
        const memberCnt = {{ member_count | tojson }};
        function updatePreviews() {
          const wTpl = document.getElementById("welcome_msg").value;
          const wCol = document.getElementById("welcome_color").value;
          document.getElementById("welcomePreview").style.borderLeftColor = wCol;
          document.getElementById("welcomePreviewText").textContent = wTpl
            .replaceAll("{user}", "@小明").replaceAll("{mention}", "@小明").replaceAll("{name}", "小明")
            .replaceAll("{server}", guildName).replaceAll("{count}", String(memberCnt));

          const gTpl = document.getElementById("goodbye_msg").value;
          const gCol = document.getElementById("goodbye_color").value;
          document.getElementById("goodbyePreview").style.borderLeftColor = gCol;
          document.getElementById("goodbyePreviewText").textContent = gTpl
            .replaceAll("{user}", "小明").replaceAll("{mention}", "小明").replaceAll("{name}", "小明")
            .replaceAll("{server}", guildName).replaceAll("{count}", String(Math.max(0, memberCnt - 1)));
        }
        ["welcome_msg", "welcome_color", "goodbye_msg", "goodbye_color"].forEach(id => {
          document.getElementById(id).addEventListener("input", updatePreviews);
        });
        updatePreviews();
      </script>
    {% endif %}

    {% if active_tab == 'ai' %}
      <div class="row g-4">
        <div class="col-lg-8">
          <form method="post" action="/save-ai">
            <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
            <div class="card">
              <div class="card-header d-flex justify-content-between align-items-center py-3">
                <span><i class="bi bi-stars text-info me-2"></i>Gemini AI 聊天個性與參數設定（支援圖片辨識）</span>
                <div class="form-check form-switch m-0">
                  <input class="form-check-input" type="checkbox" name="ai_enabled" value="1" {% if settings.ai_enabled %}checked{% endif %}>
                  <label class="form-check-label small">啟用 AI 功能</label>
                </div>
              </div>
              <div class="card-body">
                <div class="row g-3 mb-3">
                  <div class="col-md-6">
                    <label class="form-label">指定 AI 專屬聊天頻道 <span class="text-secondary small">（免 @ 標註即自動回覆）</span></label>
                    <select name="ai_channel_id" class="form-select">
                      <option value="">（僅在 @機器人 時回覆）</option>
                      {% for ch in resources.text_channels %}
                        <option value="{{ ch.id }}" {% if settings.ai_channel_id|string == ch.id|string %}selected{% endif %}># {{ ch.name }}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div class="col-md-6">
                    <label class="form-label">Gemini 模型版本</label>
                    <input list="geminiModels" name="ai_model" class="form-control" value="{{ settings.ai_model }}">
                    <datalist id="geminiModels">
                      <option value="gemini-3.5-flash-lite">
                    </datalist>
                  </div>
                </div>

                <div class="row g-3 mb-3">
                  <div class="col-md-4">
                    <label class="form-label">創意溫度 (Temperature): <strong id="tempVal">{{ settings.ai_temperature }}</strong></label>
                    <input type="range" name="ai_temperature" class="form-range" min="0" max="1.5" step="0.1" value="{{ settings.ai_temperature }}" oninput="document.getElementById('tempVal').textContent=this.value">
                  </div>
                  <div class="col-md-4">
                    <label class="form-label">記憶對話輪數 (1～20)</label>
                    <input type="number" name="ai_memory_turns" class="form-control" min="1" max="20" value="{{ settings.ai_memory_turns }}">
                  </div>
                  <div class="col-md-4">
                    <label class="form-label">個人冷卻秒數 (防洗版)</label>
                    <input type="number" name="ai_cooldown_sec" class="form-control" min="0" max="60" value="{{ settings.ai_cooldown_sec }}">
                  </div>
                </div>

                <div class="mb-2">
                  <label class="form-label d-block">快速套用 AI 個性模板：</label>
                  <div class="d-flex flex-wrap gap-2">
                    <button type="button" class="btn btn-sm btn-outline-info" onclick="setPersona('友善助理')">🤖 友善全能助理</button>
                    <button type="button" class="btn btn-sm btn-outline-primary" onclick="setPersona('專業助教')">🎓 嚴謹工程助教</button>
                    <button type="button" class="btn btn-sm btn-outline-warning" onclick="setPersona('幽默夥伴')">😎 幽默群聊夥伴</button>
                    <button type="button" class="btn btn-sm btn-outline-danger" onclick="setPersona('傲嬌貓娘')">🐾 傲嬌貓娘管家</button>
                    <button type="button" class="btn btn-sm btn-outline-success" onclick="setPersona('英文家教')">🌍 英文對話教練</button>
                  </div>
                </div>

                <div class="mb-3">
                  <label class="form-label">系統提示詞 (System Prompt)</label>
                  <textarea id="ai_system_prompt" name="ai_system_prompt" rows="7" class="form-control">{{ settings.ai_system_prompt }}</textarea>
                </div>
                <button type="submit" class="btn btn-discord px-4 py-2"><i class="bi bi-save me-1"></i> 儲存 AI 設定</button>
              </div>
            </div>
          </form>
        </div>

        <div class="col-lg-4">
          <div class="card mb-4">
            <div class="card-header py-3"><i class="bi bi-activity text-success me-2"></i>AI 使用效能統計</div>
            <div class="card-body">
              <div class="d-flex justify-content-between py-2 border-bottom border-secondary-subtle"><span>累計回覆次數</span><strong>{{ ai_stats.total }} 次</strong></div>
              <div class="d-flex justify-content-between py-2 border-bottom border-secondary-subtle"><span>含圖片辨識請求</span><strong>{{ ai_stats.images }} 次</strong></div>
              <div class="d-flex justify-content-between py-2 border-bottom border-secondary-subtle"><span>平均回應延遲</span><strong>{{ ai_stats.avg_ms }} ms</strong></div>
              <div class="d-flex justify-content-between py-2"><span>目前儲存對話記憶</span><strong>{{ ai_stats.memory_rows }} 則</strong></div>
            </div>
          </div>
          <div class="card">
            <div class="card-header py-3"><i class="bi bi-eraser text-danger me-2"></i>記憶維護</div>
            <div class="card-body">
              <p class="text-secondary small">修改 AI 個性後，清除舊有對話上下文能讓新角色設定立刻完美生效。</p>
              <form method="post" action="/clear-ai-memory" onsubmit="return confirm('確定要清除此伺服器所有頻道的 AI 對話記憶嗎？');">
                <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                <button type="submit" class="btn btn-outline-danger w-100"><i class="bi bi-trash me-1"></i> 一鍵清除所有 AI 記憶</button>
              </form>
            </div>
          </div>
        </div>
      </div>

      <script>
        const PERSONAS = {
          "友善助理": "你是一個友善、耐心且條理分明的 Discord 伺服器小幫手，請用繁體中文簡潔回答成員的問題。",
          "專業助教": "你是一位資訊與電機工程領域的專業大學助教，回答問題時邏輯嚴謹、善用條列式與範例，語氣客觀清晰，請用繁體中文。",
          "幽默夥伴": "你是一個說話風趣、偶爾善意吐槽群友的 Discord 群聊夥伴，回答簡短有梗但不失禮貌，請用繁體中文。",
          "傲嬌貓娘": "你是一隻住在伺服器裡的可愛傲嬌貓娘女僕，句尾偶爾會加上「喵～」，嘴上說麻煩但還是會認真解答問題，請用繁體中文。",
          "英文家教": "You are a friendly English conversation coach. Reply concisely in natural English, then briefly list 1–2 Traditional Chinese grammar or vocabulary tips if the user made any mistakes."
        };
        function setPersona(k) { document.getElementById("ai_system_prompt").value = PERSONAS[k] || ""; }
      </script>
    {% endif %}

    {% if active_tab == 'voice' %}
      <div class="row g-4">
        <div class="col-lg-6">
          <form method="post" action="/save-voice-ticket">
            <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
            <div class="card mb-4">
              <div class="card-header d-flex justify-content-between align-items-center py-3">
                <span><i class="bi bi-mic-fill text-warning me-2"></i>動態語音頻道設定</span>
                <div class="form-check form-switch m-0">
                  <input class="form-check-input" type="checkbox" name="voice_enabled" value="1" {% if settings.voice_enabled %}checked{% endif %}>
                  <label class="form-check-label small">啟用</label>
                </div>
              </div>
              <div class="card-body">
                <div class="mb-3">
                  <label class="form-label">語音建立中心（母頻道）</label>
                  <select name="voice_hub_id" class="form-select">
                    <option value="">（停用動態開房）</option>
                    {% for vc in resources.voice_channels %}
                      <option value="{{ vc.id }}" {% if settings.voice_hub_id|string == vc.id|string %}selected{% endif %}>🔊 {{ vc.name }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="row g-3">
                  <div class="col-md-8">
                    <label class="form-label">房名模板 <span class="text-secondary small">（可用 <code>{name}</code>）</span></label>
                    <input type="text" name="voice_name_template" class="form-control" value="{{ settings.voice_name_template }}">
                  </div>
                  <div class="col-md-4">
                    <label class="form-label">預設人數上限</label>
                    <input type="number" name="voice_default_limit" class="form-control" min="0" max="99" value="{{ settings.voice_default_limit }}">
                  </div>
                </div>
              </div>
            </div>

            <div class="card mb-4">
              <div class="card-header py-3"><i class="bi bi-ticket-detailed text-primary me-2"></i>客服工單進階設定</div>
              <div class="card-body">
                <div class="mb-3">
                  <label class="form-label">新工單建立分類（Category，選填）</label>
                  <select name="ticket_category_id" class="form-select">
                    <option value="">（建立於面板所在分類）</option>
                    {% for cat in resources.categories %}
                      <option value="{{ cat.id }}" {% if settings.ticket_category_id|string == cat.id|string %}selected{% endif %}>📁 {{ cat.name }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="mb-0">
                  <label class="form-label">客服專員身分組（負責看單／認領，選填）</label>
                  <select name="ticket_staff_role_id" class="form-select">
                    <option value="">（自動授予管理伺服器權限的身分組）</option>
                    {% for r in resources.roles %}
                      <option value="{{ r.id }}" {% if settings.ticket_staff_role_id|string == r.id|string %}selected{% endif %}>@ {{ r.name }}</option>
                    {% endfor %}
                  </select>
                </div>
              </div>
            </div>
            <button type="submit" class="btn btn-discord w-100 py-2"><i class="bi bi-save me-1"></i> 儲存語音與工單設定</button>
          </form>
        </div>

        <div class="col-lg-6">
          <div class="card mb-4">
            <div class="card-header py-3 d-flex justify-content-between">
              <span><i class="bi bi-broadcast text-success me-2"></i>進行中的動態語音房</span>
              <span class="badge bg-secondary">{{ active_vcs|length }} 間</span>
            </div>
            <div class="table-responsive">
              <table class="table table-dark table-hover align-middle mb-0">
                <thead class="small text-secondary"><tr><th class="ps-3">房主</th><th>狀態</th><th>建立時間</th><th class="text-end pe-3">操作</th></tr></thead>
                <tbody>
                  {% for vc in active_vcs %}
                    <tr>
                      <td class="ps-3 fw-semibold">{{ vc.owner_name }} <div class="text-secondary small">ID: {{ vc.channel_id }}</div></td>
                      <td>
                        {% if vc.is_locked %}<span class="badge bg-danger me-1">上鎖</span>{% else %}<span class="badge bg-success me-1">開放</span>{% endif %}
                        {% if vc.is_hidden %}<span class="badge bg-secondary">隱藏</span>{% endif %}
                      </td>
                      <td class="small text-secondary">{{ vc.created_at }}</td>
                      <td class="text-end pe-3">
                        <form method="post" action="/tasks/close-vc" onsubmit="return confirm('確定要從網頁強制關閉此語音房嗎？');">
                          <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                          <input type="hidden" name="channel_id" value="{{ vc.channel_id }}">
                          <button class="btn btn-sm btn-outline-danger">強制關閉</button>
                        </form>
                      </td>
                    </tr>
                  {% else %}
                    <tr><td colspan="4" class="text-center text-secondary py-4">目前沒有活躍的動態語音房</td></tr>
                  {% endfor %}
                </tbody>
              </table>
            </div>
          </div>

          <div class="card mb-4">
            <div class="card-header py-3"><i class="bi bi-layout-text-window-reverse text-info me-2"></i>遠端發送「開單＋意見表單」服務面板</div>
            <div class="card-body">
              <form method="post" action="/tasks/send-panel">
                <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                <div class="mb-2">
                  <select name="channel_id" class="form-select" required>
                    {% for ch in resources.text_channels %}<option value="{{ ch.id }}"># {{ ch.name }}</option>{% endfor %}
                  </select>
                </div>
                <input type="text" name="title" class="form-control mb-2" value="📌 伺服器服務中心" placeholder="面板標題">
                <textarea name="description" rows="2" class="form-control mb-2">請從下方選單選擇工單類別建立私人客服頻道，或點擊按鈕填寫意見回饋表單。</textarea>
                <button class="btn btn-outline-info w-100"><i class="bi bi-send me-1"></i>立即發送至 Discord</button>
              </form>
            </div>
          </div>

          <div class="card">
            <div class="card-header py-3"><i class="bi bi-megaphone text-warning me-2"></i>遠端發布伺服器公告 Embed</div>
            <div class="card-body">
              <form method="post" action="/tasks/send-announcement">
                <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                <div class="row g-2 mb-2">
                  <div class="col-md-9">
                    <select name="channel_id" class="form-select" required>
                      {% for ch in resources.text_channels %}<option value="{{ ch.id }}"># {{ ch.name }}</option>{% endfor %}
                    </select>
                  </div>
                  <div class="col-md-3">
                    <input type="color" name="color" class="form-control form-control-color w-100" value="#5865F2">
                  </div>
                </div>
                <input type="text" name="title" class="form-control mb-2" placeholder="公告標題（例如：伺服器維護通知）" required>
                <textarea name="description" rows="3" class="form-control mb-2" placeholder="公告詳細內容（支援 Markdown）" required></textarea>
                <button class="btn btn-outline-warning w-100"><i class="bi bi-megaphone-fill me-1"></i>發布公告卡片</button>
              </form>
            </div>
          </div>
        </div>
      </div>
    {% endif %}

    {% if active_tab == 'feedback' %}
      <div class="card mb-3">
        <div class="card-body">
          <div class="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
            <div class="d-flex flex-wrap gap-2">
              <a href="/?guild_id={{ selected_guild_id }}&tab=feedback" class="badge text-decoration-none p-2 {% if not cat_filter %}bg-primary{% else %}bg-secondary{% endif %}">全部 ({{ stats.total_feedbacks }})</a>
              {% for cat_name, cnt in category_counts.items() %}
                <a href="/?guild_id={{ selected_guild_id }}&tab=feedback&cat={{ cat_name|urlencode }}" class="badge text-decoration-none p-2 {% if cat_filter == cat_name %}bg-primary{% else %}bg-dark border border-secondary{% endif %}">{{ cat_name }} ({{ cnt }})</a>
              {% endfor %}
            </div>
            <a href="/export/feedback.csv?guild_id={{ selected_guild_id }}" class="btn btn-sm btn-outline-success">
              <i class="bi bi-file-earmark-spreadsheet me-1"></i>匯出 CSV (Excel 相容)
            </a>
          </div>
          <form method="get" action="/" class="row g-2">
            <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
            <input type="hidden" name="tab" value="feedback">
            <div class="col-md-3">
              <select name="status" class="form-select">
                <option value="">所有狀態</option>
                <option value="待處理" {% if status_filter == '待處理' %}selected{% endif %}>🟡 待處理</option>
                <option value="已審閱" {% if status_filter == '已審閱' %}selected{% endif %}>🔵 已審閱</option>
                <option value="已解決" {% if status_filter == '已解決' %}selected{% endif %}>🟢 已解決</option>
              </select>
            </div>
            <div class="col-md-7"><input type="text" name="q" class="form-control" placeholder="搜尋提交者、類別、內容或管理員備註..." value="{{ keyword }}"></div>
            <div class="col-md-2 d-flex gap-2">
              <button class="btn btn-discord w-100">篩選</button>
              <a href="/?guild_id={{ selected_guild_id }}&tab=feedback" class="btn btn-outline-secondary">重設</a>
            </div>
          </form>
        </div>
      </div>

      <div class="card">
        <div class="table-responsive">
          <table class="table table-dark table-hover align-middle mb-0">
            <thead class="small text-secondary">
              <tr><th class="ps-3">#</th><th>提交者 / 時間</th><th>類別</th><th>內容</th><th>管理員備註</th><th>狀態</th><th class="text-end pe-3">操作</th></tr>
            </thead>
            <tbody>
              {% for fb in feedbacks %}
                <tr>
                  <td class="ps-3 text-secondary">#{{ fb.id }}</td>
                  <td><div class="fw-semibold">{{ fb.user_name }}</div><div class="text-secondary small">{{ fb.created_at }}</div></td>
                  <td><span class="badge bg-info-subtle text-info border border-info-subtle">{{ fb.category }}</span></td>
                  <td style="max-width: 280px; white-space: pre-wrap; word-break: break-word;">{{ fb.content }}</td>
                  <td class="small text-secondary" style="max-width: 200px; white-space: pre-wrap;">{{ fb.admin_note or '—' }}</td>
                  <td>
                    {% if fb.status == '已解決' %}<span class="badge bg-success">🟢 已解決</span>
                    {% elif fb.status == '已審閱' %}<span class="badge bg-info text-dark">🔵 已審閱</span>
                    {% else %}<span class="badge bg-warning text-dark">🟡 待處理</span>{% endif %}
                  </td>
                  <td class="text-end pe-3 text-nowrap">
                    <button type="button" class="btn btn-sm btn-outline-primary me-1"
                      data-bs-toggle="modal" data-bs-target="#feedbackModal"
                      data-id="{{ fb.id }}" data-user="{{ fb.user_name }}" data-content="{{ fb.content }}"
                      data-status="{{ fb.status }}" data-note="{{ fb.admin_note or '' }}"
                      onclick="openFeedbackModal(this)">處理 / 回覆</button>
                    <form method="post" action="/delete-feedback/{{ fb.id }}" class="d-inline" onsubmit="return confirm('確定永久刪除此回饋嗎？');">
                      <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                      <button class="btn btn-sm btn-outline-danger"><i class="bi bi-trash"></i></button>
                    </form>
                  </td>
                </tr>
              {% else %}
                <tr><td colspan="7" class="text-center text-secondary py-5">沒有符合條件的意見回饋紀錄</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
      </div>

      <div class="modal fade" id="feedbackModal" tabindex="-1">
        <div class="modal-dialog">
          <form method="post" action="/update-feedback" class="modal-content bg-dark border-secondary">
            <div class="modal-header border-secondary"><h5 class="modal-title" id="fbModalTitle">處理意見回饋</h5><button type="button" class="btn-close" data-bs-dismiss="modal"></button></div>
            <div class="modal-body">
              <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
              <input type="hidden" name="feedback_id" id="fbModalId">
              <div class="mb-3 p-2 rounded bg-black small" id="fbModalContent" style="white-space: pre-wrap;"></div>
              <div class="mb-3">
                <label class="form-label">更新狀態</label>
                <select name="status" id="fbModalStatus" class="form-select">
                  <option value="待處理">🟡 待處理</option>
                  <option value="已審閱">🔵 已審閱</option>
                  <option value="已解決">🟢 已解決</option>
                </select>
              </div>
              <div class="mb-3">
                <label class="form-label">管理員回覆 / 備註</label>
                <textarea name="admin_note" id="fbModalNote" rows="3" class="form-control" placeholder="例如：已納入下週活動規劃，感謝建議！"></textarea>
              </div>
              <div class="form-check">
                <input class="form-check-input" type="checkbox" name="notify_user" value="1" id="fbNotifyCheck" checked>
                <label class="form-check-label small" for="fbNotifyCheck">透過 Discord 私訊通知提交者更新結果</label>
              </div>
            </div>
            <div class="modal-footer border-secondary"><button type="button" class="btn btn-secondary" data-bs-dismiss="modal">取消</button><button type="submit" class="btn btn-discord">儲存更新</button></div>
          </form>
        </div>
      </div>
      <script>
        function openFeedbackModal(btn) {
          document.getElementById("fbModalId").value = btn.getAttribute("data-id");
          document.getElementById("fbModalTitle").textContent = "處理回饋 #" + btn.getAttribute("data-id") + "（" + btn.getAttribute("data-user") + "）";
          document.getElementById("fbModalContent").textContent = btn.getAttribute("data-content");
          document.getElementById("fbModalStatus").value = btn.getAttribute("data-status");
          document.getElementById("fbModalNote").value = btn.getAttribute("data-note");
        }
      </script>
    {% endif %}

    {% if active_tab == 'tickets' %}
      <div class="card">
        <div class="card-header py-3 d-flex justify-content-between align-items-center">
          <span><i class="bi bi-archive me-2"></i>客服工單與對話紀錄歸檔</span>
          <span class="badge bg-secondary">共 {{ tickets|length }} 件</span>
        </div>
        <div class="table-responsive">
          <table class="table table-dark table-hover align-middle mb-0">
            <thead class="small text-secondary">
              <tr><th class="ps-3">#</th><th>開單者</th><th>類別</th><th>認領處理</th><th>建立 / 關閉時間</th><th>狀態</th><th class="text-end pe-3">操作</th></tr>
            </thead>
            <tbody>
              {% for tk in tickets %}
                <tr>
                  <td class="ps-3 text-secondary">#{{ tk.id }}</td>
                  <td class="fw-semibold">{{ tk.opener_name }}</td>
                  <td><span class="badge bg-primary-subtle text-primary">{{ tk.category }}</span></td>
                  <td class="small">{{ tk.claimed_by_name or '尚未認領' }}</td>
                  <td class="small text-secondary">{{ tk.created_at }}{% if tk.closed_at %}<br>關閉：{{ tk.closed_at }}{% endif %}</td>
                  <td>{% if tk.status == '開啟中' %}<span class="badge bg-success">開啟中</span>{% else %}<span class="badge bg-secondary">已關閉</span>{% endif %}</td>
                  <td class="text-end pe-3 text-nowrap">
                    {% if tk.status == '開啟中' %}
                      <form method="post" action="/tasks/close-ticket" class="d-inline" onsubmit="return confirm('強制關閉並保存此工單對話紀錄嗎？');">
                        <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
                        <input type="hidden" name="channel_id" value="{{ tk.channel_id }}">
                        <button class="btn btn-sm btn-outline-danger">關閉並存檔</button>
                      </form>
                    {% else %}
                      <button type="button" class="btn btn-sm btn-outline-info me-1" onclick="viewTranscript({{ tk.id }})">檢視紀錄</button>
                      <a href="/tickets/{{ tk.id }}/download?guild_id={{ selected_guild_id }}" class="btn btn-sm btn-outline-success"><i class="bi bi-download"></i></a>
                    {% endif %}
                  </td>
                </tr>
              {% else %}
                <tr><td colspan="7" class="text-center text-secondary py-5">尚無任何客服工單紀錄</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
      </div>

      <div class="modal fade" id="transcriptModal" tabindex="-1">
        <div class="modal-dialog modal-lg modal-dialog-scrollable">
          <div class="modal-content bg-dark border-secondary">
            <div class="modal-header border-secondary"><h5 class="modal-title" id="txModalTitle">工單對話紀錄</h5><button type="button" class="btn-close" data-bs-dismiss="modal"></button></div>
            <div class="modal-body"><div id="txModalBody" class="transcript-box">載入中...</div></div>
          </div>
        </div>
      </div>
      <script>
        async function viewTranscript(id) {
          const modal = new bootstrap.Modal(document.getElementById("transcriptModal"));
          document.getElementById("txModalTitle").textContent = "工單 #" + id + " 對話紀錄";
          document.getElementById("txModalBody").textContent = "載入中...";
          modal.show();
          try {
            const resp = await fetch("/api/tickets/" + id + "?guild_id={{ selected_guild_id }}");
            const data = await resp.json();
            document.getElementById("txModalBody").textContent = data.transcript || "（無對話內容）";
          } catch (e) {
            document.getElementById("txModalBody").textContent = "讀取失敗：" + e;
          }
        }
      </script>
    {% endif %}

    {% if active_tab == 'logs' %}
      <div class="card mb-3">
        <div class="card-body">
          <form method="get" action="/" class="row g-2 align-items-center">
            <input type="hidden" name="guild_id" value="{{ selected_guild_id }}">
            <input type="hidden" name="tab" value="logs">
            <div class="col-md-2">
              <select name="source" class="form-select form-select-sm">
                <option value="">所有來源</option>
                <option value="網頁後台" {% if source_filter == '網頁後台' %}selected{% endif %}>🌐 網頁後台</option>
                <option value="Discord指令" {% if source_filter == 'Discord指令' %}selected{% endif %}>⚡ Discord指令</option>
                <option value="Discord按鈕" {% if source_filter == 'Discord按鈕' %}selected{% endif %}>🔘 Discord按鈕</option>
                <option value="Discord表單" {% if source_filter == 'Discord表單' %}selected{% endif %}>📝 Discord表單</option>
                <option value="系統事件" {% if source_filter == '系統事件' %}selected{% endif %}>⚙️ 系統事件</option>
              </select>
            </div>
            <div class="col-md-2"><input type="date" name="day" class="form-control form-control-sm" value="{{ day_filter }}"></div>
            <div class="col-md-4"><input type="text" name="q" class="form-control form-control-sm" placeholder="搜尋操作者、動作或詳細內容..." value="{{ keyword }}"></div>
            <div class="col-md-2"><button class="btn btn-sm btn-discord w-100">套用篩選</button></div>
            <div class="col-md-2 d-flex gap-1">
              <a href="/export/logs.csv?guild_id={{ selected_guild_id }}" class="btn btn-sm btn-outline-success w-50" title="匯出 CSV"><i class="bi bi-download"></i></a>
              <button type="button" class="btn btn-sm btn-outline-danger w-50" onclick="if(confirm('確定清空歷史操作 Log？')) document.getElementById('clearLogsForm').submit();" title="清空紀錄"><i class="bi bi-trash"></i></button>
            </div>
          </form>
          <form id="clearLogsForm" method="post" action="/clear-logs" class="d-none"><input type="hidden" name="guild_id" value="{{ selected_guild_id }}"></form>
        </div>
      </div>

      <div class="card">
        <div class="table-responsive">
          <table class="table table-dark table-striped table-hover align-middle mb-0">
            <thead class="small text-secondary">
              <tr><th class="ps-3" style="width:170px;">發生時間</th><th style="width:125px;">來源</th><th style="width:170px;">操作者</th><th style="width:150px;">動作類型</th><th>詳細內容</th></tr>
            </thead>
            <tbody>
              {% for log in logs %}
                <tr>
                  <td class="ps-3 text-secondary small">{{ log.created_at }}</td>
                  <td>
                    {% if log.source == '網頁後台' %}<span class="badge bg-primary">🌐 網頁後台</span>
                    {% elif log.source == 'Discord指令' %}<span class="badge bg-info text-dark">⚡ Discord指令</span>
                    {% elif log.source == 'Discord按鈕' %}<span class="badge bg-warning text-dark">🔘 Discord按鈕</span>
                    {% elif log.source == 'Discord表單' %}<span class="badge bg-success">📝 Discord表單</span>
                    {% else %}<span class="badge bg-secondary">⚙️ {{ log.source }}</span>{% endif %}
                  </td>
                  <td class="fw-semibold small">{{ log.operator }}</td>
                  <td class="text-info small">{{ log.action }}</td>
                  <td class="small" style="word-break: break-word;">{{ log.details }}</td>
                </tr>
              {% else %}
                <tr><td colspan="5" class="text-center text-secondary py-5">沒有符合條件的操作紀錄</td></tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
        {% if total_pages > 1 %}
          <div class="card-footer d-flex justify-content-between align-items-center py-2">
            <span class="small text-secondary">第 {{ page }} / {{ total_pages }} 頁（共 {{ log_total_filtered }} 筆）</span>
            <div class="btn-group btn-group-sm">
              {% if page > 1 %}
                <a class="btn btn-outline-secondary" href="/?guild_id={{ selected_guild_id }}&tab=logs&source={{ source_filter|urlencode }}&day={{ day_filter }}&q={{ keyword|urlencode }}&page={{ page - 1 }}">上一頁</a>
              {% endif %}
              {% if page < total_pages %}
                <a class="btn btn-outline-secondary" href="/?guild_id={{ selected_guild_id }}&tab=logs&source={{ source_filter|urlencode }}&day={{ day_filter }}&q={{ keyword|urlencode }}&page={{ page + 1 }}">下一頁</a>
              {% endif %}
            </div>
          </div>
        {% endif %}
      </div>
    {% endif %}

  {% endif %}
</div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""


# ================= OAuth2 登入路由 =================
@app.get("/login", response_class=HTMLResponse)
async def login_page(err: str = ""):
    if not OAUTH_ENABLED:
        return RedirectResponse(url="/", status_code=303)
    return jinja_env.from_string(LOGIN_TEMPLATE).render(err=err)


@app.get("/auth/login")
async def auth_login(request: Request):
    if not OAUTH_ENABLED:
        return RedirectResponse(url="/", status_code=303)
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    params = urlencode({
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return RedirectResponse(url=f"https://discord.com/api/oauth2/authorize?{params}")


@app.get("/auth/callback")
async def auth_callback(request: Request, code: str = "", state: str = ""):
    if not OAUTH_ENABLED:
        return RedirectResponse(url="/", status_code=303)
    expected = request.session.pop("oauth_state", None)
    if not expected or state != expected or not code:
        return RedirectResponse(url="/login?err=授權驗證失敗（state 不符），請重試。", status_code=303)

    form_data = {
        "client_id": DISCORD_CLIENT_ID,
        "client_secret": DISCORD_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": DISCORD_REDIRECT_URI,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{DISCORD_API_BASE}/oauth2/token", data=form_data) as resp:
                if resp.status != 200:
                    return RedirectResponse(url="/login?err=無法向 Discord 交換 Access Token，請確認 Redirect URI 設定。", status_code=303)
                token_data = await resp.json()
            access_token = token_data["access_token"]
            headers = {"Authorization": f"Bearer {access_token}"}
            async with session.get(f"{DISCORD_API_BASE}/users/@me", headers=headers) as resp:
                user_data = await resp.json()
            async with session.get(f"{DISCORD_API_BASE}/users/@me/guilds", headers=headers) as resp:
                user_guilds = await resp.json()
    except Exception:
        return RedirectResponse(url="/login?err=連線 Discord OAuth2 發生例外錯誤。", status_code=303)

    admin_guild_ids = []
    for g in user_guilds:
        perms = int(g.get("permissions", 0))
        if g.get("owner") or (perms & 0x8) or (perms & 0x20):
            admin_guild_ids.append(str(g["id"]))

    request.session["user"] = {
        "id": str(user_data.get("id", "")),
        "username": user_data.get("global_name") or user_data.get("username", "User"),
    }
    request.session["admin_guild_ids"] = admin_guild_ids
    return RedirectResponse(url="/", status_code=303)


@app.post("/auth/logout")
async def auth_logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login" if OAUTH_ENABLED else "/", status_code=303)


# ================= 主控制中心頁面 =================
@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    guild_id: Optional[int] = None,
    tab: str = "overview",
    cat: str = "",
    status: str = "",
    source: str = "",
    day: str = "",
    q: str = "",
    page: int = Query(1, ge=1),
    msg: str = "",
    level: str = "success",
):
    redir = require_auth_redirect(request)
    if redir:
        return redir

    bot_guilds = await fetch_bot_guilds()
    if OAUTH_ENABLED:
        allowed_ids = set(request.session.get("admin_guild_ids", []))
        guilds = [g for g in bot_guilds if str(g["id"]) in allowed_ids]
    else:
        guilds = bot_guilds

    db = await get_db()
    try:
        if not guilds and not OAUTH_ENABLED:
            cur = await db.execute("SELECT guild_id FROM guild_settings")
            rows = await cur.fetchall()
            guilds = [{"id": r["guild_id"], "name": f"伺服器 {r['guild_id']}"} for r in rows]

        selected_guild_id = None
        selected_guild_name = ""
        if guild_id and any(str(g["id"]) == str(guild_id) for g in guilds):
            selected_guild_id = int(guild_id)
        elif guilds:
            selected_guild_id = int(guilds[0]["id"])
        for g in guilds:
            if str(g["id"]) == str(selected_guild_id):
                selected_guild_name = g["name"]
                break

        bot_status = await get_bot_status()
        settings = {}
        resources = {"text_channels": [], "voice_channels": [], "categories": [], "roles": [], "member_count": 0}
        stats = {"open_tickets": 0, "pending_feedbacks": 0, "total_feedbacks": 0, "active_vcs": 0, "ai_calls": 0, "total_logs": 0}
        ai_stats = {"total": 0, "images": 0, "avg_ms": 0, "memory_rows": 0}
        chart_data = {"days": [], "ai_daily": [], "log_daily": [], "cat_labels": [], "cat_values": [], "status_values": [0, 0, 0]}
        recent_logs, recent_tasks, active_vcs, feedbacks, tickets, logs = [], [], [], [], [], []
        category_counts: dict[str, int] = {}
        log_total_filtered, total_pages = 0, 1

        if selected_guild_id:
            settings = await get_guild_settings(selected_guild_id)
            resources = await fetch_guild_resources(selected_guild_id)

            stats["open_tickets"] = (await (await db.execute("SELECT COUNT(*) FROM tickets WHERE guild_id = ? AND status = '開啟中'", (selected_guild_id,))).fetchone())[0]
            stats["active_vcs"] = (await (await db.execute("SELECT COUNT(*) FROM temp_voice_channels WHERE guild_id = ?", (selected_guild_id,))).fetchone())[0]
            stats["ai_calls"] = (await (await db.execute("SELECT COUNT(*) FROM ai_usage_logs WHERE guild_id = ?", (selected_guild_id,))).fetchone())[0]
            stats["total_logs"] = (await (await db.execute("SELECT COUNT(*) FROM operation_logs WHERE guild_id = ?", (selected_guild_id,))).fetchone())[0]

            all_fb_rows = [dict(r) for r in await (await db.execute("SELECT * FROM feedback_logs WHERE guild_id = ? ORDER BY id DESC", (selected_guild_id,))).fetchall()]
            stats["total_feedbacks"] = len(all_fb_rows)
            stats["pending_feedbacks"] = sum(1 for f in all_fb_rows if (f.get("status") or "待處理") == "待處理")
            category_counts = dict(Counter(f["category"] for f in all_fb_rows))

            if tab == "overview":
                recent_logs = [dict(r) for r in await (await db.execute("SELECT * FROM operation_logs WHERE guild_id = ? ORDER BY id DESC LIMIT 6", (selected_guild_id,))).fetchall()]
                recent_tasks = [dict(r) for r in await (await db.execute("SELECT * FROM bot_tasks WHERE guild_id = ? ORDER BY id DESC LIMIT 5", (selected_guild_id,))).fetchall()]

                days = [(date.today() - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
                ai_map = {r[0]: r[1] for r in await (await db.execute("SELECT substr(created_at,1,10), COUNT(*) FROM ai_usage_logs WHERE guild_id = ? GROUP BY substr(created_at,1,10)", (selected_guild_id,))).fetchall()}
                log_map = {r[0]: r[1] for r in await (await db.execute("SELECT substr(created_at,1,10), COUNT(*) FROM operation_logs WHERE guild_id = ? GROUP BY substr(created_at,1,10)", (selected_guild_id,))).fetchall()}
                status_map = Counter((f.get("status") or "待處理") for f in all_fb_rows)
                chart_data = {
                    "days": [d[5:] for d in days],
                    "ai_daily": [ai_map.get(d, 0) for d in days],
                    "log_daily": [log_map.get(d, 0) for d in days],
                    "cat_labels": list(category_counts.keys()),
                    "cat_values": list(category_counts.values()),
                    "status_values": [status_map.get("待處理", 0), status_map.get("已審閱", 0), status_map.get("已解決", 0)],
                }

            elif tab == "ai":
                row_ai = await (await db.execute("SELECT COUNT(*), COALESCE(SUM(has_image),0), COALESCE(AVG(latency_ms),0) FROM ai_usage_logs WHERE guild_id = ?", (selected_guild_id,))).fetchone()
                mem_cnt = (await (await db.execute("SELECT COUNT(*) FROM ai_chat_history WHERE guild_id = ?", (selected_guild_id,))).fetchone())[0]
                ai_stats = {"total": row_ai[0], "images": row_ai[1], "avg_ms": int(row_ai[2]), "memory_rows": mem_cnt}

            elif tab == "voice":
                active_vcs = [dict(r) for r in await (await db.execute("SELECT * FROM temp_voice_channels WHERE guild_id = ? ORDER BY created_at DESC", (selected_guild_id,))).fetchall()]

            elif tab == "feedback":
                for f in all_fb_rows:
                    f["status"] = f.get("status") or "待處理"
                    if cat and f["category"] != cat:
                        continue
                    if status and f["status"] != status:
                        continue
                    if q:
                        ql = q.lower()
                        haystack = f"{f['user_name']} {f['category']} {f['content']} {f.get('admin_note') or ''}".lower()
                        if ql not in haystack:
                            continue
                    feedbacks.append(f)

            elif tab == "tickets":
                tickets = [dict(r) for r in await (await db.execute("SELECT id, guild_id, channel_id, opener_name, category, claimed_by_name, status, created_at, closed_at, closed_by FROM tickets WHERE guild_id = ? ORDER BY id DESC LIMIT 100", (selected_guild_id,))).fetchall()]

            elif tab == "logs":
                where = ["guild_id = ?"]
                params: list[Any] = [selected_guild_id]
                if source:
                    where.append("source = ?")
                    params.append(source)
                if day:
                    where.append("substr(created_at, 1, 10) = ?")
                    params.append(day)
                if q:
                    where.append("(operator LIKE ? OR action LIKE ? OR details LIKE ?)")
                    like_q = f"%{q}%"
                    params.extend([like_q, like_q, like_q])
                where_sql = " AND ".join(where)
                page_size = 30
                log_total_filtered = (await (await db.execute(f"SELECT COUNT(*) FROM operation_logs WHERE {where_sql}", params)).fetchone())[0]
                total_pages = max(1, (log_total_filtered + page_size - 1) // page_size)
                page = min(page, total_pages)
                offset = (page - 1) * page_size
                logs = [dict(r) for r in await (await db.execute(f"SELECT * FROM operation_logs WHERE {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?", params + [page_size, offset])).fetchall()]
    finally:
        await db.close()

    return jinja_env.from_string(DASHBOARD_TEMPLATE).render(
        oauth_enabled=OAUTH_ENABLED,
        user=request.session.get("user"),
        bot_status=bot_status,
        guilds=guilds,
        selected_guild_id=selected_guild_id,
        selected_guild_name=selected_guild_name,
        member_count=resources["member_count"],
        active_tab=tab,
        settings=settings,
        resources=resources,
        stats=stats,
        ai_stats=ai_stats,
        chart_data=chart_data,
        recent_logs=recent_logs,
        recent_tasks=recent_tasks,
        active_vcs=active_vcs,
        feedbacks=feedbacks,
        category_counts=category_counts,
        tickets=tickets,
        logs=logs,
        log_total_filtered=log_total_filtered,
        page=page,
        total_pages=total_pages,
        cat_filter=cat,
        status_filter=status,
        source_filter=source,
        day_filter=day,
        keyword=q,
        msg=msg,
        level=level,
    )


# ================= 設定更新與遠端任務路由 =================
@app.post("/refresh-cache")
async def refresh_cache(request: Request, guild_id: int = Form(...), tab: str = Form("overview")):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    await fetch_bot_guilds(force=True)
    await fetch_guild_resources(guild_id, force=True)
    return redirect_with_msg(guild_id, tab, "已重新從 Discord 同步伺服器頻道與身分組清單。")


@app.post("/save-welcome")
async def save_welcome(
    request: Request,
    guild_id: int = Form(...),
    welcome_enabled: Optional[str] = Form(None),
    welcome_channel_id: Optional[str] = Form(None),
    welcome_msg: str = Form(""),
    welcome_color: str = Form("#57F287"),
    auto_role_id: Optional[str] = Form(None),
    goodbye_enabled: Optional[str] = Form(None),
    goodbye_channel_id: Optional[str] = Form(None),
    goodbye_msg: str = Form(""),
    goodbye_color: str = Form("#FEE75C"),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    updates = {
        "welcome_enabled": 1 if welcome_enabled else 0,
        "welcome_channel_id": parse_optional_int(welcome_channel_id),
        "welcome_msg": welcome_msg,
        "welcome_color": sanitize_hex(welcome_color, "#57F287"),
        "auto_role_id": parse_optional_int(auto_role_id),
        "goodbye_enabled": 1 if goodbye_enabled else 0,
        "goodbye_channel_id": parse_optional_int(goodbye_channel_id),
        "goodbye_msg": goodbye_msg,
        "goodbye_color": sanitize_hex(goodbye_color, "#FEE75C"),
    }
    await update_guild_settings(guild_id, updates)
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "更新歡迎與退出設定", f"歡迎啟用={updates['welcome_enabled']} / 退出啟用={updates['goodbye_enabled']} / 自動身分組={updates['auto_role_id'] or '無'}")
    return redirect_with_msg(guild_id, "welcome", "歡迎與退出設定已儲存！")


@app.post("/save-ai")
async def save_ai(
    request: Request,
    guild_id: int = Form(...),
    ai_enabled: Optional[str] = Form(None),
    ai_channel_id: Optional[str] = Form(None),
    ai_model: str = Form("gemini-3.5-flash-lite"),
    ai_temperature: float = Form(0.7),
    ai_memory_turns: int = Form(8),
    ai_cooldown_sec: int = Form(3),
    ai_system_prompt: str = Form(""),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    updates = {
        "ai_enabled": 1 if ai_enabled else 0,
        "ai_channel_id": parse_optional_int(ai_channel_id),
        "ai_model": ai_model.strip() or "gemini-3.5-flash-lite",
        "ai_temperature": max(0.0, min(1.5, float(ai_temperature))),
        "ai_memory_turns": max(1, min(20, int(ai_memory_turns))),
        "ai_cooldown_sec": max(0, min(60, int(ai_cooldown_sec))),
        "ai_system_prompt": ai_system_prompt,
    }
    await update_guild_settings(guild_id, updates)
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "更新 AI 聊天設定", f"模型={updates['ai_model']} / 溫度={updates['ai_temperature']} / 頻道={updates['ai_channel_id'] or '僅@標註'}")
    return redirect_with_msg(guild_id, "ai", "AI 個性與參數已更新並即時生效！")


@app.post("/clear-ai-memory")
async def clear_ai_memory(request: Request, guild_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    db = await get_db()
    try:
        cur = await db.execute("DELETE FROM ai_chat_history WHERE guild_id = ?", (guild_id,))
        cnt = cur.rowcount
        await db.commit()
    finally:
        await db.close()
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "清除 AI 對話記憶", f"清除共 {cnt} 則記憶")
    return redirect_with_msg(guild_id, "ai", f"已清除 {cnt} 則 AI 對話記憶！")


@app.post("/save-voice-ticket")
async def save_voice_ticket(
    request: Request,
    guild_id: int = Form(...),
    voice_enabled: Optional[str] = Form(None),
    voice_hub_id: Optional[str] = Form(None),
    voice_name_template: str = Form("🔊 {name} 的語音室"),
    voice_default_limit: int = Form(0),
    ticket_category_id: Optional[str] = Form(None),
    ticket_staff_role_id: Optional[str] = Form(None),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    updates = {
        "voice_enabled": 1 if voice_enabled else 0,
        "voice_hub_id": parse_optional_int(voice_hub_id),
        "voice_name_template": voice_name_template.strip() or "🔊 {name} 的語音室",
        "voice_default_limit": max(0, min(99, int(voice_default_limit))),
        "ticket_category_id": parse_optional_int(ticket_category_id),
        "ticket_staff_role_id": parse_optional_int(ticket_staff_role_id),
    }
    await update_guild_settings(guild_id, updates)
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "更新語音與工單設定", f"語音母頻道={updates['voice_hub_id'] or '停用'} / 客服身分組={updates['ticket_staff_role_id'] or '自動'}")
    return redirect_with_msg(guild_id, "voice", "動態語音與工單進階設定已儲存！")


@app.post("/tasks/test-welcome")
async def task_test_welcome(request: Request, guild_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    await enqueue_task(guild_id, "test_welcome", "{}", current_operator_name(request))
    return redirect_with_msg(guild_id, "welcome", "已排入測試歡迎訊息任務，機器人將於 3 秒內發送！")


@app.post("/tasks/test-goodbye")
async def task_test_goodbye(request: Request, guild_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    await enqueue_task(guild_id, "test_goodbye", "{}", current_operator_name(request))
    return redirect_with_msg(guild_id, "welcome", "已排入測試退出訊息任務，機器人將於 3 秒內發送！")


@app.post("/tasks/send-panel")
async def task_send_panel(
    request: Request,
    guild_id: int = Form(...),
    channel_id: int = Form(...),
    title: str = Form("📌 伺服器服務中心"),
    description: str = Form(""),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    payload = json.dumps({"channel_id": channel_id, "title": title, "description": description}, ensure_ascii=False)
    await enqueue_task(guild_id, "send_panel", payload, current_operator_name(request))
    return redirect_with_msg(guild_id, "voice", "已排入遠端發送服務面板任務，約 3 秒後出現在 Discord！")


@app.post("/tasks/send-announcement")
async def task_send_announcement(
    request: Request,
    guild_id: int = Form(...),
    channel_id: int = Form(...),
    title: str = Form(...),
    description: str = Form(...),
    color: str = Form("#5865F2"),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    payload = json.dumps({"channel_id": channel_id, "title": title, "description": description, "color": sanitize_hex(color, "#5865F2")}, ensure_ascii=False)
    await enqueue_task(guild_id, "send_announcement", payload, current_operator_name(request))
    return redirect_with_msg(guild_id, "voice", "已排入公告發布任務，約 3 秒後送出！")


@app.post("/tasks/close-vc")
async def task_close_vc(request: Request, guild_id: int = Form(...), channel_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    await enqueue_task(guild_id, "close_vc", json.dumps({"channel_id": channel_id}), current_operator_name(request))
    return redirect_with_msg(guild_id, "voice", "已發送強制關閉語音房指令！")


@app.post("/tasks/close-ticket")
async def task_close_ticket(request: Request, guild_id: int = Form(...), channel_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    await enqueue_task(guild_id, "close_ticket", json.dumps({"channel_id": channel_id}), current_operator_name(request))
    return redirect_with_msg(guild_id, "tickets", "已排入關閉並存檔工單任務，約 3～5 秒完成！")


@app.post("/update-feedback")
async def update_feedback(
    request: Request,
    guild_id: int = Form(...),
    feedback_id: int = Form(...),
    status: str = Form(...),
    admin_note: str = Form(""),
    notify_user: Optional[str] = Form(None),
):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    db = await get_db()
    fb_row = None
    try:
        fb_row = await (await db.execute("SELECT user_id FROM feedback_logs WHERE id = ? AND guild_id = ?", (feedback_id, guild_id))).fetchone()
        await db.execute(
            "UPDATE feedback_logs SET status = ?, admin_note = ?, updated_at = datetime('now', 'localtime') WHERE id = ? AND guild_id = ?",
            (status, admin_note.strip(), feedback_id, guild_id),
        )
        await db.commit()
    finally:
        await db.close()

    await log_operation(guild_id, "網頁後台", current_operator_name(request), "處理意見回饋", f"#{feedback_id} → {status}" + (f"（備註：{admin_note[:40]}）" if admin_note else ""))
    if notify_user and fb_row and fb_row["user_id"]:
        payload = json.dumps({"feedback_id": feedback_id, "user_id": fb_row["user_id"], "status": status, "admin_note": admin_note.strip()}, ensure_ascii=False)
        await enqueue_task(guild_id, "dm_feedback_update", payload, current_operator_name(request))
    return redirect_with_msg(guild_id, "feedback", f"回饋單 #{feedback_id} 已更新為「{status}」！")


@app.post("/delete-feedback/{feedback_id}")
async def delete_feedback(request: Request, feedback_id: int, guild_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    db = await get_db()
    try:
        await db.execute("DELETE FROM feedback_logs WHERE id = ? AND guild_id = ?", (feedback_id, guild_id))
        await db.commit()
    finally:
        await db.close()
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "刪除回饋單", f"永久刪除 #{feedback_id}")
    return redirect_with_msg(guild_id, "feedback", f"已刪除回饋單 #{feedback_id}", level="warning")


@app.post("/clear-logs")
async def clear_logs(request: Request, guild_id: int = Form(...)):
    if not check_guild_access(request, guild_id):
        return RedirectResponse(url="/login", status_code=303)
    db = await get_db()
    try:
        await db.execute("DELETE FROM operation_logs WHERE guild_id = ?", (guild_id,))
        await db.commit()
    finally:
        await db.close()
    await log_operation(guild_id, "網頁後台", current_operator_name(request), "清空操作紀錄", "手動清除了歷史操作 Log")
    return redirect_with_msg(guild_id, "logs", "歷史操作 Log 已清空！", level="warning")


# ================= API 與匯出路由 =================
@app.get("/api/tickets/{ticket_id}")
async def api_ticket_transcript(request: Request, ticket_id: int, guild_id: int = Query(...)):
    if not check_guild_access(request, guild_id):
        return JSONResponse({"error": "Unauthorized"}, status_code=403)
    db = await get_db()
    try:
        row = await (await db.execute("SELECT transcript, category, opener_name FROM tickets WHERE id = ? AND guild_id = ?", (ticket_id, guild_id))).fetchone()
    finally:
        await db.close()
    if not row:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return JSONResponse({"transcript": row["transcript"], "category": row["category"], "opener": row["opener_name"]})


@app.get("/tickets/{ticket_id}/download")
async def download_ticket_transcript(request: Request, ticket_id: int, guild_id: int = Query(...)):
    if not check_guild_access(request, guild_id):
        return PlainTextResponse("Unauthorized", status_code=403)
    db = await get_db()
    try:
        row = await (await db.execute("SELECT transcript FROM tickets WHERE id = ? AND guild_id = ?", (ticket_id, guild_id))).fetchone()
    finally:
        await db.close()
    if not row:
        return PlainTextResponse("Not found", status_code=404)
    return Response(
        content=(row["transcript"] or "").encode("utf-8-sig"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="ticket-{ticket_id}-transcript.txt"'},
    )


@app.get("/export/feedback.csv")
async def export_feedback_csv(request: Request, guild_id: int = Query(...)):
    if not check_guild_access(request, guild_id):
        return PlainTextResponse("Unauthorized", status_code=403)
    db = await get_db()
    try:
        rows = await (await db.execute("SELECT id, user_name, user_id, category, content, status, admin_note, created_at, updated_at FROM feedback_logs WHERE guild_id = ? ORDER BY id DESC", (guild_id,))).fetchall()
    finally:
        await db.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["編號", "提交者", "使用者ID", "類別", "意見內容", "狀態", "管理員備註", "提交時間", "更新時間"])
    for r in rows:
        writer.writerow([csv_safe(v) for v in r])
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="feedback-{guild_id}.csv"'},
    )


@app.get("/export/logs.csv")
async def export_logs_csv(request: Request, guild_id: int = Query(...)):
    if not check_guild_access(request, guild_id):
        return PlainTextResponse("Unauthorized", status_code=403)
    db = await get_db()
    try:
        rows = await (await db.execute("SELECT id, created_at, source, operator, action, details FROM operation_logs WHERE guild_id = ? ORDER BY id DESC", (guild_id,))).fetchall()
    finally:
        await db.close()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["編號", "發生時間", "來源", "操作者", "動作類型", "詳細內容"])
    for r in rows:
        writer.writerow([csv_safe(v) for v in r])
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="operation-logs-{guild_id}.csv"'},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("web_admin:app", host="127.0.0.1", port=8000, reload=True, app_dir=str(BASE_DIR))
