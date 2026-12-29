"""Single-file localhost HTTP + SSE server for Hugin Dashboard."""

from __future__ import annotations

import json
import queue
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from hugin.adapters import build_attempt_handoff
from hugin.config import RuntimeSettings, load_presets, load_settings
from hugin.models import MERGE_RESOLVE_ATTEMPTS, Card, CardStatus, Priority, TrustLevel
from hugin.notifications import notify_human
from hugin.report import render_markdown, result_view
from hugin.runner import WorkerRunner
from hugin.store import BoardStore

SSE_SUBSCRIBER_QUEUE_SIZE = 64
SSE_KEEPALIVE_SECONDS = 25.0
ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LONG_BRIEF_CHARACTERS = 500
LONG_BRIEF_LINES = 8
# Vendored files served under /static/, by exact basename; anything else is not found.
STATIC_DIR = Path(__file__).parent / "static"
STATIC_ASSETS = {"mermaid.min.js": "text/javascript; charset=utf-8"}
STATIC_CACHE_CONTROL = "public, max-age=86400, immutable"
# Everything comes from this server. Inline script and style are needed by the single-file dashboard.
DASHBOARD_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

DEFAULT_PROMPTS = [
    ("prompts/rca.md", "prompts/rca.md (RCA · Full workspace + AWS/k8s/Humio/OpsRamp)"),
    ("prompts/implement.md", "prompts/implement.md (Implementation / Fix)"),
    ("prompts/orchestrate.md", "prompts/orchestrate.md (Lead Orchestrator · 1-level decomposition + fan-in)"),
    ("prompts/draft.md", "prompts/draft.md (Fast Draft / Spike)"),
    ("prompts/review.md", "prompts/review.md (Defensive Review / Risk Audit)"),
    ("prompts/research.md", "prompts/research.md (Technical Research / Options Comparison)"),
]

DEFAULT_ISOLATIONS = [
    ("ovnfs_ephemeral", "ovnfs_ephemeral (virtual isolation · auto-clean after Done)"),
    ("ovnfs_mergeable", "ovnfs_mergeable (virtual isolation · reviewable merge)"),
    ("host_direct", "host_direct (run on host · no CoW isolation)"),
]

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en" data-theme="midnight">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Hugin</title>
<script src="/static/mermaid.min.js"></script>
<link id="favicon" rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%23312e81'/%3E%3Cstop offset='1' stop-color='%230f172a'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='32' height='32' rx='8' fill='url(%23g)'/%3E%3Cpath d='M13.5 5L19.8 4.6 28.8 8 27 9.6 20.8 10.2 23.2 11.4 18.6 12.6 19.6 16.8 15.2 21.8 10 27.2 8.2 25.4 12 20.2 4 17.6 9.8 15.2 5.4 11.8 11.8 11 12.8 7.4Z' fill='%23f8fafc'/%3E%3Cpolygon points='15.4,7 19.4,7.5 18.2,9.2 15.8,8.6' fill='%231e1b4b'/%3E%3C/svg%3E" />
<style>
  :root {
    --bg:#0b0e14;--surface:#121722;--surface-2:#171d29;--border:#293247;--fg:#e6eaf2;--muted:#929db3;
    --p0:#fb7185;--p0-bg:rgba(251,113,133,.12);--p1:#fb923c;--p1-bg:rgba(251,146,60,.12);
    --deep:#60a5fa;--deep-bg:rgba(96,165,250,.13);--ok:#4ade80;--ok-bg:rgba(74,222,128,.12);--accent:#818cf8;
    --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;
    --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,"PingFang SC",sans-serif;
  }
  [data-theme="daylight"] {
    --bg:#f4f6fa;--surface:#ffffff;--surface-2:#f0f3f9;--border:#dde3ee;--fg:#182032;--muted:#64748b;--accent:#4f46e5;
  }
  .brand-mark{width:28px;height:28px;display:block;filter:drop-shadow(0 4px 8px rgba(49,46,129,.24))}
  .live-pill{display:inline-flex;align-items:center;gap:6px;padding:3px 8px;border-radius:999px;border:1px solid var(--border);background:var(--surface-2);font-size:11px;color:var(--muted)}
  .live-pill i{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .q-item,.detail-head,.card-box,.inbox-card,.tl-item,.reply-bar{box-shadow:0 6px 18px rgba(2,6,23,.10),inset 0 1px 0 rgba(255,255,255,.035)}
  .q-item,.detail-head,.card-box,.inbox-card,.tl-item{transition:border-color .14s,box-shadow .14s,transform .14s}
  .q-item:hover,.card-box:hover,.inbox-card:hover,.tl-item:hover{transform:translateY(-1px)}
  .q-item.kind-SPIKE{border-left-color:#a855f7}.q-item.kind-FEAT{border-left-color:#22c55e}.q-item.kind-BUG{border-left-color:#fb7185}.q-item.kind-RCA{border-left-color:#fb923c}.q-item.kind-REVIEW{border-left-color:#60a5fa}.q-item.kind-CHORE{border-left-color:#94a3b8}
  .detail-head.active-card,.card-box.blocked-card{background-image:radial-gradient(circle at 5% 0%,rgba(129,140,248,.16),transparent 38%)}
  .detail-body{max-width:980px;width:100%;margin:0 auto}
  .kind-pill{font-weight:700}.kind-SPIKE{color:#c4b5fd}.kind-FEAT{color:#86efac}.kind-BUG{color:#fda4af}.kind-RCA{color:#fdba74}.kind-REVIEW{color:#93c5fd}.kind-CHORE{color:#cbd5e1}
  [data-theme="daylight"] .kind-SPIKE{color:#7e22ce}[data-theme="daylight"] .kind-FEAT{color:#15803d}[data-theme="daylight"] .kind-BUG{color:#be123c}[data-theme="daylight"] .kind-RCA{color:#c2410c}[data-theme="daylight"] .kind-REVIEW{color:#1d4ed8}[data-theme="daylight"] .kind-CHORE{color:#475569}
  .drawer-bg{position:fixed;inset:0;background:rgba(2,6,23,.42);opacity:0;pointer-events:none;transition:opacity .18s;z-index:40}
  .drawer-bg.open{opacity:1;pointer-events:auto}
  .drawer{position:fixed;top:0;right:0;height:100%;width:68vw;max-width:1180px;background:var(--surface);border-left:1px solid var(--border);box-shadow:-18px 0 44px rgba(2,6,23,.28);transform:translateX(100%);transition:transform .22s ease;z-index:41;display:flex;flex-direction:column}
  .drawer.open{transform:none}.drawer-head{height:52px;padding:8px 12px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:8px}.drawer-wrap{flex:1;min-height:0;display:grid;grid-template-columns:190px minmax(0,1fr)}
  .drawer-toc{border-right:1px solid var(--border);overflow-y:auto;padding:12px}.drawer-toc a{display:block;color:var(--muted);text-decoration:none;padding:4px 6px;border-radius:5px}.drawer-toc a:hover{color:var(--fg);background:var(--surface-2)}
  .drawer-body{overflow-y:auto;padding:18px 24px}.drawer-body .md{max-width:980px;margin:0 auto}.drawer-foot{padding:8px 12px;border-top:1px solid var(--border);color:var(--muted);font-size:11px}
  .drawer-copy{min-width:64px}@media(max-width:900px){.drawer{width:68vw}.drawer-wrap{grid-template-columns:1fr}.drawer-toc{display:none}.drawer-body{padding:14px}}
  *{box-sizing:border-box}
  html,body{height:100%;margin:0;background:var(--bg);color:var(--fg);font-family:var(--sans);font-size:13px;line-height:1.45}
  button,select,input,textarea{font-family:inherit;font-size:12px;color:var(--fg)}
  .app{display:flex;flex-direction:column;height:100%}
  .topbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;padding:8px 14px;background:var(--surface);border-bottom:1px solid var(--border);gap:12px;flex-shrink:0}
  .brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:14px}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--ok)}
  .top-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
  .view-switcher{display:inline-flex;align-items:center;gap:2px;padding:3px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2)}
  .view-switcher button{border:0;background:transparent;color:var(--muted);padding:5px 9px;border-radius:6px;cursor:pointer;font-weight:650;white-space:nowrap}
  .view-switcher button.active{background:var(--surface);color:var(--fg);box-shadow:0 1px 3px rgba(2,6,23,.18)}
  .btn{background:var(--surface-2);border:1px solid var(--border);padding:5px 10px;border-radius:6px;cursor:pointer;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
  .btn:hover{border-color:var(--accent)}
  .btn-primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
  .btn-ok{background:var(--ok-bg);border-color:var(--ok);color:var(--ok);font-weight:600}
  .btn-danger{background:var(--p0-bg);border-color:var(--p0);color:var(--p0);font-weight:600}
  .btn-warn{background:var(--p1-bg);border-color:var(--p1);color:var(--p1);font-weight:600}
  .pill{display:inline-flex;align-items:center;gap:4px;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600;border:1px solid transparent}
  .pill-p0{background:var(--p0-bg);color:var(--p0);border-color:rgba(239,68,68,.35)}
  .pill-p1{background:var(--p1-bg);color:var(--p1);border-color:rgba(245,158,11,.35)}
  .pill-p2{background:var(--deep-bg);color:var(--deep);border-color:rgba(59,130,246,.35)}
  .pill-p3{background:var(--surface-2);color:var(--muted);border-color:var(--border)}
  .pill-deep{background:var(--deep-bg);color:var(--deep);border-color:rgba(59,130,246,.35)}
  .pill-ok{background:var(--ok-bg);color:var(--ok);border-color:rgba(34,197,94,.35)}
  .pill-muted{background:var(--surface-2);color:var(--muted);border-color:var(--border)}
  .inbox{background:var(--surface);border-bottom:1px solid var(--border);padding:10px 14px;flex-shrink:0}
  .inbox-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
  .inbox-title{font-weight:700;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);display:flex;align-items:center;gap:8px}
  .inbox-list{display:flex;flex-direction:column;gap:8px;max-height:220px;overflow:auto}
  .inbox-card{background:var(--surface-2);border:1px solid var(--border);border-left:3px solid var(--p1);border-radius:8px;padding:9px 12px;display:flex;flex-direction:column;gap:7px}
  .inbox-card.p0{border-left-color:var(--p0)}
  .inbox-row1{display:flex;align-items:center;justify-content:space-between;gap:10px}
  .inbox-card-title{font-weight:600;cursor:pointer}
  .inbox-controls{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
  .sel-wrap{display:inline-flex;align-items:center;gap:5px;font-size:11px;color:var(--muted)}
  .sel-wrap select,.comment-in,.field-in{background:var(--surface);border:1px solid var(--border);border-radius:5px;padding:4px 7px}
  .sel-wrap select.overridden{border-color:var(--p1);color:var(--p1)}
  .comment-in{flex:1;min-width:180px}
  .main{display:flex;flex:1;min-height:0;overflow:hidden}
  .queue{width:340px;min-width:280px;background:var(--surface);border-right:1px solid var(--border);overflow-y:auto;padding:10px;display:flex;flex-direction:column;gap:6px}
  .q-group-title{font-size:11px;font-weight:700;text-transform:uppercase;color:var(--muted);padding:6px 4px 2px;display:flex;justify-content:space-between}
  .q-item{background:var(--surface-2);border:1px solid var(--border);border-left:3px solid var(--border);border-radius:7px;padding:8px 10px;cursor:pointer;display:flex;flex-direction:column;gap:4px}
  .q-item.selected{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
  .q-item.p0{border-left-color:var(--p0)}
  .q-item.p1{border-left-color:var(--p1)}
  .q-item.p2{border-left-color:var(--deep)}
  .q-item.p3{border-left-color:var(--border)}
  .q-item.deep{border-left-color:var(--deep)}
  .q-item.review{border-left-color:var(--ok)}
  .q-item.done{opacity:.65}
  .q-item.dimmed{opacity:.48;filter:saturate(.4)}
  .q-item-top{display:flex;align-items:center;justify-content:space-between;gap:6px}
  .q-id{font-family:var(--mono);font-size:11px;color:var(--muted)}
  .q-title{font-weight:600;font-size:12.5px}
  .q-meta{display:flex;flex-wrap:wrap;gap:5px;align-items:center;font-size:11px;color:var(--muted)}
  .detail{flex:1;min-width:0;overflow-y:auto;overflow-wrap:anywhere;padding:14px 18px;display:flex;flex-direction:column;gap:12px}
  .detail-head{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px;display:flex;flex-direction:column;gap:8px}
  .detail-title{font-size:16px;font-weight:700}
  .detail-meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
  .detail-actions{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
  .detail-head .btn:not(.btn-ok){padding:3px 8px}
  .card-box{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:10px 12px}
  .result-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px}
  .result-summary{font-weight:600;margin-top:6px}
  .gates{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin-top:6px;font-size:11px;color:var(--muted)}
  .gates code{font-family:var(--mono);color:var(--fg);overflow-wrap:anywhere}
  .decisions-box{display:flex;flex-direction:column;gap:6px;margin:8px 0}
  .decision-card{background:var(--surface-2);border:1px solid var(--border);border-radius:7px;padding:8px 10px}
  .decision-card.needs-ack{background:var(--p1-bg);border-left:3px solid var(--p1)}
  .decision-card-head{display:flex;align-items:center;gap:7px;margin-bottom:6px}
  .decision-card-head code{font-family:var(--mono);font-size:11px;color:var(--fg)}
  .decision-card-head .decision-category{background:var(--surface);border:1px solid var(--border);border-radius:999px;padding:1px 7px;font-size:11px;color:var(--muted)}
  .decision-card-head .decision-ack{margin-left:auto}
  .decision-card-rows{display:grid;grid-template-columns:90px minmax(0,1fr);gap:4px 10px;font-size:12px}
  .decision-card-label{color:var(--muted);font-weight:700}
  .decision-card-value{color:var(--fg);white-space:pre-wrap;overflow-wrap:anywhere}
  @media(max-width:600px){.decision-card-rows{grid-template-columns:78px minmax(0,1fr)}}
  .diff-stat{font-family:var(--mono);font-size:11px;color:var(--muted);white-space:pre-wrap;overflow:auto;max-height:96px;margin:6px 0 0}
  .report-pre,.md{background:var(--bg);border:1px solid var(--border);border-radius:6px;margin:8px 0 0;overflow-wrap:anywhere}
  .report-pre{padding:10px;font-family:var(--mono);font-size:12px;white-space:pre-wrap}
  .md{min-width:0;max-width:100%;padding:4px 14px;line-height:1.55;overflow-wrap:anywhere}
  .md h1,.md h2,.md h3,.md h4,.md h5,.md h6{line-height:1.25;margin:10px 0 6px;color:var(--fg)}
  .md h1{font-size:17px}.md h2{font-size:15px}.md h3{font-size:14px}.md h4,.md h5,.md h6{font-size:13px}
  .md p,.md ul,.md ol{margin:6px 0}
  .md li{margin:2px 0}
  .md code{font-family:var(--mono);font-size:12px;background:var(--surface-2);border:1px solid var(--border);border-radius:4px;padding:1px 4px}
  .md pre{max-width:100%;background:var(--surface-2);border:1px solid var(--border);border-radius:6px;padding:10px;overflow-x:auto;overflow-wrap:normal}
  .md pre code{border:0;background:none;padding:0}
  .md table{display:block;width:max-content;max-width:100%;overflow-x:auto;border-collapse:collapse;margin:8px 0}
  .md th,.md td{border:1px solid var(--border);padding:5px 8px;text-align:left;vertical-align:top}
  .md th{background:var(--surface-2)}
  .md blockquote{margin:8px 0;padding:4px 10px;border-left:3px solid var(--border);color:var(--muted)}
  .md a{color:var(--accent)}
  .md hr{border:0;border-top:1px solid var(--border);margin:10px 0}
  .mermaid-block{display:block;overflow-x:auto;margin:10px 0;padding:10px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2);text-align:center}
  .mermaid-block svg{max-width:100%;height:auto}
  .mermaid-error{display:block;margin:10px 0;padding:10px;border:1px solid var(--p0);border-radius:8px;background:var(--p0-bg);overflow-x:auto;color:var(--fg)}
  .mermaid-error code{white-space:pre;font-family:var(--mono)}
  .callout{margin:10px 0;padding:10px 12px;border:1px solid var(--border);border-left:4px solid var(--accent);border-radius:8px;background:var(--surface-2)}
  .callout-title{font-weight:700;margin-bottom:4px}
  .callout-note{border-left-color:#60a5fa}.callout-tip{border-left-color:#4ade80}.callout-important{border-left-color:#a78bfa}.callout-warning{border-left-color:#fb923c}.callout-caution{border-left-color:#fb7185}
  [data-theme="daylight"] .mermaid-block,[data-theme="daylight"] .callout{background:#f8fafc}
  .brief{min-width:0}
  .brief-clamped{max-height:168px;overflow:hidden}
  .brief-toggle{align-self:flex-start;padding:0;color:var(--accent);border:0;background:none;font-size:12px;cursor:pointer}
  .timeline{display:flex;flex-direction:column;gap:7px}
  .tl-item{background:var(--surface);border:1px solid var(--border);border-radius:7px;padding:8px 11px}
  .tl-item.human{border-left:3px solid var(--ok)}
  .tl-item.ai{border-left:3px solid var(--accent)}
  .tl-head{display:flex;justify-content:space-between;gap:8px;font-size:11px;color:var(--muted);margin-bottom:3px}
  .tl-text{min-width:0;max-width:100%}
  .q-item.merging{border-left-color:var(--deep)}
  .q-item.resolving_conflict{border-left-color:var(--p1)}
  .merge-banner{border-left:3px solid var(--deep)}
  .merge-banner.resolving_conflict{border-left-color:var(--p1)}
  .merge-banner ul{margin:6px 0 0;padding-left:18px;font-family:var(--mono);font-size:12px}
  .reply-bar{display:flex;gap:8px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:8px 10px}
  .toast{position:fixed;bottom:14px;right:14px;background:var(--surface-2);border:1px solid var(--accent);padding:8px 12px;border-radius:7px;font-size:12px;opacity:0;pointer-events:none;transition:opacity .18s}
  .toast.show{opacity:1}
  .view-root{flex:1;min-height:0;overflow:hidden}
  .view-root.hidden{display:none}
  .board-view{height:100%;overflow-x:auto;padding:14px;display:grid;grid-template-columns:repeat(5,minmax(220px,1fr));gap:10px;align-items:start}
  .board-progress{position:absolute;left:0;right:0;top:0;height:3px;background:var(--border);overflow:hidden}
  .board-progress i{display:block;height:100%;background:var(--ok)}
  .k-col{position:relative;background:var(--surface);border:1px solid var(--border);border-radius:9px;padding:8px;display:flex;flex-direction:column;gap:7px;max-height:100%;overflow-y:auto}
  .k-col-head{display:flex;justify-content:space-between;align-items:center;padding:3px 2px 7px;border-bottom:1px solid var(--border);font-size:11px;font-weight:750;text-transform:uppercase;letter-spacing:.04em}
  .k-count{font-family:var(--mono);color:var(--muted);font-size:10px}
  .k-card{position:relative;background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:8px 9px 8px 12px;display:flex;flex-direction:column;gap:5px;cursor:pointer;box-shadow:0 5px 14px rgba(2,6,23,.10);border-left:3px solid var(--k-color,var(--muted))}
  .k-card:hover{border-color:var(--accent);transform:translateY(-1px)}
  .k-card.kind-SPIKE{--k-color:#a855f7}.k-card.kind-FEAT{--k-color:#22c55e}.k-card.kind-BUG{--k-color:#fb7185}.k-card.kind-RCA{--k-color:#fb923c}.k-card.kind-REVIEW{--k-color:#60a5fa}.k-card.kind-CHORE{--k-color:#94a3b8}
  .k-top,.k-meta{display:flex;align-items:center;justify-content:space-between;gap:5px;flex-wrap:wrap}
  .k-title{font-size:12.5px;font-weight:650;line-height:1.35}
  .k-time{font-family:var(--mono);font-size:10.5px;color:var(--muted)}
  .history-view{height:100%;overflow:auto;padding:16px 20px;display:flex;flex-direction:column;gap:12px}
  .hist-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:9px}
  .hist-toolbar input,.hist-toolbar select{background:var(--surface-2);border:1px solid var(--border);border-radius:6px;padding:6px 8px}
  .hist-toolbar input{min-width:180px}
  .hist-table-wrap{overflow-x:auto;border:1px solid var(--border);border-radius:8px;background:var(--surface)}
  .hist-table{width:100%;border-collapse:collapse;min-width:780px}
  .hist-table th,.hist-table td{padding:9px 10px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap}
  .hist-table th{background:var(--surface-2);color:var(--muted);font-size:10.5px;text-transform:uppercase;letter-spacing:.04em}
  .hist-table tr:hover td{background:var(--surface-2)}
  .hist-link{color:var(--accent);background:none;border:0;padding:0;cursor:pointer;font-weight:650}
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <svg class="brand-mark" viewBox="0 0 32 32" aria-label="R2 Nordic Raven"><defs><linearGradient id="brandg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#312e81"/><stop offset="1" stop-color="#0f172a"/></linearGradient></defs><rect width="32" height="32" rx="8" fill="url(#brandg)"/><path d="M13.5 5L19.8 4.6 28.8 8 27 9.6 20.8 10.2 23.2 11.4 18.6 12.6 19.6 16.8 15.2 21.8 10 27.2 8.2 25.4 12 20.2 4 17.6 9.8 15.2 5.4 11.8 11.8 11 12.8 7.4Z" fill="#f8fafc"/><polygon points="15.4,7 19.4,7.5 18.2,9.2 15.8,8.6" fill="#1e1b4b"/></svg>
      <span>Hugin</span>
      <span id="sseLabel" class="live-pill"><i></i><span>Live</span></span>
    </div>
    <nav class="view-switcher" aria-label="Dashboard view">
      <button id="viewFocus" data-view="focus">Focus / Triage</button>
      <button id="viewBoard" data-view="board">Board</button>
      <button id="viewHistory" data-view="history">History &amp; Archive</button>
    </nav>
    <div class="top-actions">
      <button id="dndBtn" class="btn" onclick="doAction('toggle_dnd','')">🔕 Do Not Disturb (P0 only)</button>
      <button id="themeBtn" class="btn" onclick="toggleTheme()">Daylight</button>
    </div>
  </header>
  <section id="inboxSection" class="inbox"></section>
  <div id="focusView" class="main view-root">
    <aside id="queuePane" class="queue"></aside>
    <main id="detailPane" class="detail"></main>
  </div>
  <div id="boardView" class="view-root hidden"></div>
  <div id="historyView" class="view-root hidden"></div>
</div>
<div id="drawerBg" class="drawer-bg" onclick="closeDrawer()"></div>
<aside id="docDrawer" class="drawer" aria-hidden="true">
  <div class="drawer-head"><div id="drawerTitle" class="detail-title">Document</div><div><button class="btn drawer-copy" onclick="copyDrawerRaw()">Copy</button><button class="btn" onclick="toggleDrawerRaw()" id="drawerRawBtn">Raw Markdown</button><button class="btn" onclick="closeDrawer()" aria-label="Close drawer">×</button></div></div>
  <div class="drawer-wrap"><nav id="drawerToc" class="drawer-toc"></nav><div id="drawerBody" class="drawer-body"></div></div>
  <div id="drawerFoot" class="drawer-foot"></div>
</aside>
<div id="toast" class="toast"></div>
<script>
let STATE = null, SELECTED_ID = null, RESPAWN_OPEN_ID = null, BLOCK_OPEN_ID = null;
const REPORT_UI = {};
const BRIEF_OPEN = new Set();
const INBOX_DRAFTS = {};
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function showToast(m){if(!m)return;const e=document.getElementById('toast');e.textContent=m;e.classList.add('show');clearTimeout(window.__t);window.__t=setTimeout(()=>e.classList.remove('show'),2500)}
function toggleTheme(){const next=document.documentElement.dataset.theme==='daylight'?'midnight':'daylight';applyTheme(next)}
function applyTheme(theme){document.documentElement.dataset.theme=theme;try{localStorage.setItem('hugin-theme',theme)}catch{}const b=document.getElementById('themeBtn');if(b)b.textContent=theme==='daylight'?'Midnight Slate':'Daylight';if(window.__drawerOpen)renderDrawer();renderMermaidIn(document)}
function initTheme(){let theme='midnight';try{theme=localStorage.getItem('hugin-theme')||'midnight'}catch{}applyTheme(theme)}
let DRAWER_RAW=false,DRAWER_REPORT=null,DRAWER_CARD=null;
let MERMAID_INITIALIZED_THEME=null;
function renderMermaidIn(root){
  if(!root||typeof root.querySelectorAll!=='function')return;
  const nodes=[...root.querySelectorAll('.mermaid-block[data-mermaid]')];
  nodes.forEach(node=>{if(!node.dataset.mermaidSrc)node.dataset.mermaidSrc=node.textContent||''});
  if(!nodes.length)return;
  if(!window.mermaid||typeof window.mermaid.render!=='function'||typeof window.mermaid.initialize!=='function'){
    nodes.forEach(node=>{const src=node.dataset.mermaidSrc||'';node.innerHTML=`<pre class="mermaid-error"><code>${esc(src)}</code></pre>`});
    return;
  }
  const theme=document.documentElement.dataset.theme==='daylight'?'default':'dark';
  if(MERMAID_INITIALIZED_THEME!==theme){window.mermaid.initialize({startOnLoad: false, securityLevel: 'strict', theme});MERMAID_INITIALIZED_THEME=theme}
  nodes.forEach((node,index)=>{
    const src=node.dataset.mermaidSrc||'';
    node.innerHTML='';
    const id=`hugin-mermaid-${Date.now()}-${index}`;
    Promise.resolve(window.mermaid.render(id,src)).then(result=>{node.innerHTML=result?.svg||''}).catch(()=>{node.innerHTML=`<pre class="mermaid-error"><code>${esc(src)}</code></pre>`});
  });
}
function sanitizeSvg(html){return String(html).replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi,'').replace(/\s(?:on\w+)\s*=\s*(['"]).*?\1/gi,'').replace(/javascript:/gi,'')}
function openDrawer(id){const c=STATE.cards.find(x=>x.id===id)||STATE.cards[0];if(!c)return;DRAWER_CARD=c;DRAWER_REPORT=c.last_output_path?reportUi(id).report:null;if(!DRAWER_REPORT&&c.last_output_path)loadReport(id,reportKey(c),true);const d=document.getElementById('docDrawer'),b=document.getElementById('drawerBg');d.classList.add('open');b.classList.add('open');d.setAttribute('aria-hidden','false');window.__drawerOpen=true;renderDrawer();}
function closeDrawer(){const d=document.getElementById('docDrawer'),b=document.getElementById('drawerBg');d.classList.remove('open');b.classList.remove('open');d.setAttribute('aria-hidden','true');window.__drawerOpen=false}
function toggleDrawerRaw(){DRAWER_RAW=!DRAWER_RAW;renderDrawer()}
async function copyDrawerRaw(){const text=DRAWER_RAW?(DRAWER_REPORT?.content||''):(DRAWER_REPORT?.content||'');try{await navigator.clipboard.writeText(text);showToast('Copied')}catch{showToast('Copy unavailable')}}
function renderDrawer(){if(!DRAWER_CARD)return;const c=DRAWER_CARD,body=document.getElementById('drawerBody'),toc=document.getElementById('drawerToc');document.getElementById('drawerTitle').textContent=`${c.id} · ${c.title}`;const raw=DRAWER_REPORT?.content||'';const html=DRAWER_REPORT?.html||'<div class="q-meta">Loading report…</div>';body.innerHTML=DRAWER_RAW?`<pre class="report-pre">${esc(raw)}</pre>`:`<div class="md">${sanitizeSvg(html)}</div>`;const hs=[...body.querySelectorAll('h1,h2,h3,h4,h5,h6')];toc.innerHTML=hs.map((h,i)=>{h.id=h.id||`doc-heading-${i}`;return `<a href="#${h.id}" onclick="document.getElementById('${h.id}')?.scrollIntoView()">${esc(h.textContent)}</a>`}).join('')||'<span class="q-meta">No headings</span>';document.getElementById('drawerFoot').textContent=`${raw?raw.length:0} chars · ${esc(c.kind||'CHORE')} · ${esc(c.status||'')}`;document.getElementById('drawerRawBtn').textContent=DRAWER_RAW?'Rendered view':'Raw Markdown';renderMermaidIn(body)}
function priorityClass(p){return p==='P0'?'pill-p0':p==='P1'?'pill-p1':p==='P2'?'pill-p2':p==='P3'?'pill-p3':p==='DEEP'?'pill-deep':'pill-muted'}
function priorityBadge(p){return `<span class="pill ${priorityClass(p)}">${esc(p)}</span>`}
async function api(p,b){const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
async function refreshState(){const r=await fetch('/api/state',{cache:'no-store'});if(!r.ok)throw new Error(`State refresh failed (${r.status})`);STATE=await r.json();if(!SELECTED_ID&&STATE.cards.length)SELECTED_ID=STATE.cards[0].id;renderAll()}
const reportUi=id=>REPORT_UI[id]??={open:false,raw:false,key:null,loading:null,report:null};
const reportKey=c=>`${c.last_output_path}|${c.updated_at}`;
async function loadReport(id,key){const ui=reportUi(id);ui.loading=key;let report=null;try{const r=await fetch('/api/output/'+encodeURIComponent(id));if(r.ok)report=await r.json()}catch{}ui.loading=null;ui.key=key;ui.report=report;if(window.__drawerOpen&&DRAWER_CARD?.id===id){DRAWER_REPORT=report;renderDrawer()}renderDetail()}
function toggleReport(id){const ui=reportUi(id);ui.open=!ui.open;if(!ui.report)ui.key=null;renderDetail()}
function toggleRawReport(id){const ui=reportUi(id);ui.raw=!ui.raw;renderDetail()}
function toggleBrief(id){BRIEF_OPEN.has(id)?BRIEF_OPEN.delete(id):BRIEF_OPEN.add(id);renderDetail()}
function getDraft(c){if(!INBOX_DRAFTS[c.id])INBOX_DRAFTS[c.id]={preset:c.preset,inject_prompt:c.inject_prompt,isolation:c.isolation,comment:''};return INBOX_DRAFTS[c.id]}
function updateDraft(id,f,v){const c=STATE.cards.find(x=>x.id===id);if(!c)return;getDraft(c)[f]=v;renderInbox()}
async function approveCard(id){const c=STATE.cards.find(x=>x.id===id);await api('/api/approve',{card_id:id,...getDraft(c)});delete INBOX_DRAFTS[id];SELECTED_ID=id}
async function rejectCard(id){const c=STATE.cards.find(x=>x.id===id);await api('/api/reject',{card_id:id,comment:getDraft(c).comment});delete INBOX_DRAFTS[id]}
async function sendComment(id){const i=document.getElementById('commentInput');if(!i||!i.value.trim())return;const t=i.value.trim();i.value='';await api('/api/comment',{card_id:id,text:t})}
async function doAction(kind,id,extra){const r=await api('/api/action',{kind,card_id:id,...(extra||{})});if(!r.ok)showToast(r.message)}
async function submitRespawn(id){const preset=document.getElementById('respawnPreset')?.value;const reset_ovnfs=!!document.getElementById('respawnReset')?.checked;const note=document.getElementById('respawnNote')?.value||'';RESPAWN_OPEN_ID=null;await doAction('respawn',id,{preset,reset_ovnfs,note})}
async function submitBlock(id){const reason=document.getElementById('blockReason')?.value||'Blocked by human';BLOCK_OPEN_ID=null;await doAction('block',id,{reason})}
async function submitUnblock(id){const note=document.getElementById('unblockNote')?.value||'Continue';await doAction('unblock',id,{note})}
function setFaviconSvg(svg){const l=document.getElementById('favicon');if(l)l.href='data:image/svg+xml,'+encodeURIComponent(svg)}
function updateAttentionProtocol(){
  const p0=STATE.cards.filter(c=>c.priority==='P0'&&(c.status==='awaiting_approval'||c.feedback_request)).length;
  const p1=STATE.cards.filter(c=>c.priority!=='P0'&&(c.status==='awaiting_approval'||c.status==='needs_review'||c.feedback_request)).length;
  if(p0>0){document.title=`🔴 ! Hugin (${p0})`;setFaviconSvg(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="15" fill="#ef4444"/><text x="16" y="23" text-anchor="middle" font-size="21" font-weight="800" fill="#fff">!</text></svg>`)}
  else if(p1>0){document.title=`(${p1}) Hugin`;setFaviconSvg(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="15" fill="#f59e0b"/><text x="16" y="22" text-anchor="middle" font-size="18" font-weight="700" fill="#fff">${p1>9?'9+':p1}</text></svg>`)}
  else{document.title='Hugin';setFaviconSvg(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="12" fill="#22c55e"/></svg>`)}
}
function renderInbox(){
  const el=document.getElementById('inboxSection');const pending=STATE.cards.filter(c=>c.status==='awaiting_approval');
  if(!pending.length){el.innerHTML='';el.style.display='none';return}
  el.style.display='block';
  el.innerHTML=`<div class="inbox-head"><div class="inbox-title">Decision Inbox <span class="pill pill-p1">${pending.length} Pending</span></div></div><div class="inbox-list">`+pending.map(c=>{
    const d=getDraft(c);
    const pO=STATE.presets.map(([v,l])=>`<option value="${esc(v)}" ${d.preset===v?'selected':''}>${esc(l)}${v===c.recommended_preset?' ★':''}</option>`).join('');
    const custom=STATE.prompts.some(([v])=>v===d.inject_prompt)?'':`<option value="${esc(d.inject_prompt)}" selected>custom text (moved to description on approve)</option>`;
    const prO=custom+STATE.prompts.map(([v,l])=>`<option value="${esc(v)}" ${d.inject_prompt===v?'selected':''}>${esc(l)}${v===c.recommended_prompt?' ★':''}</option>`).join('');
    const iO=STATE.isolations.map(([v,l])=>`<option value="${esc(v)}" ${d.isolation===v?'selected':''}>${esc(l)}${v===c.recommended_isolation?' ★':''}</option>`).join('');
    return `<div class="inbox-card ${c.priority==='P0'?'p0':''}"><div class="inbox-row1"><div>${priorityBadge(c.priority)} <span class="q-id">${esc(c.id)}</span> <span class="inbox-card-title" onclick="SELECTED_ID='${esc(c.id)}';renderAll()">${esc(c.title)}</span></div></div><div class="inbox-controls"><label class="sel-wrap">Preset <select class="${d.preset!==c.recommended_preset?'overridden':''}" onchange="updateDraft('${esc(c.id)}','preset',this.value)">${pO}</select></label><label class="sel-wrap">Playbook <select class="${d.inject_prompt!==c.recommended_prompt?'overridden':''}" onchange="updateDraft('${esc(c.id)}','inject_prompt',this.value)">${prO}</select></label><label class="sel-wrap">Isolation <select class="${d.isolation!==c.recommended_isolation?'overridden':''}" onchange="updateDraft('${esc(c.id)}','isolation',this.value)">${iO}</select></label><input class="comment-in" placeholder="Comment (trust=high)..." value="${esc(d.comment)}" oninput="getDraft(STATE.cards.find(x=>x.id==='${esc(c.id)}')).comment=this.value" /><button class="btn btn-primary" onclick="approveCard('${esc(c.id)}')">Approve and dispatch</button><button class="btn btn-danger" onclick="rejectCard('${esc(c.id)}')">Reject</button></div></div>`;
  }).join('')+`</div>`;
}
const MERGE_PHASES={merging:['pill-deep','⇪ merging'],resolving_conflict:['pill-p1','⚔ resolving conflict']};
const canMerge=c=>c.mergeable&&c.status==='needs_review';
const blockedWhy=c=>c.blocked_reason||(c.depends_on?`Waiting for ${c.depends_on} to be Done`:'');
function statusPill(c){
  if(c.status==='done')return '<span class="pill pill-ok">done</span>';
  const phase=MERGE_PHASES[c.status];
  if(!phase)return `<span class="pill pill-muted">${esc(c.status)}</span>`;
  const attempt=c.status==='resolving_conflict'?` ${c.merge.attempt}/${STATE.merge_attempts}`:'';
  return `<span class="pill ${phase[0]}">${phase[1]}${attempt}</span>`;
}
function overlapBadge(c){
  const o=c.overlap;if(!o)return '';
  const detail=o.paths.join(', ')+(o.resolved?` (${o.resolved})`:'');
  return `<span class="pill ${o.resolved?'pill-muted':'pill-p1'}" title="${esc(detail)}">⚡ overlaps ${esc(o.other_card)}</span>`;
}
function mergeBanner(c){
  if(!MERGE_PHASES[c.status])return '';
  const files=c.merge.conflicts.map(p=>`<li>${esc(p)}</li>`).join('');
  const text=c.status==='merging'?'In the merge queue for this folder. Nothing to do.':`The worker is resolving a merge conflict in its own checkout (attempt ${c.merge.attempt} of ${STATE.merge_attempts}). The main folder is untouched; you are only asked if this cannot be settled automatically.`;
  return `<div class="card-box merge-banner ${c.status}">${statusPill(c)}<div style="margin-top:4px">${text}</div>${files?`<ul>${files}</ul>`:''}</div>`;
}
function doneButtons(c){
  const id=esc(c.id),skipsMerge=canMerge(c)||MERGE_PHASES[c.status],ack=!!c.decision_ack_required;
  if(c.status==='done')return '<span class="pill pill-ok">Done · read-only</span>';
  const mergeLabel=ack?'✓ Ack &amp; Merge':'✓ Merge &amp; Done';
  const doneLabel=ack?'✓ Ack &amp; Done':'✓ Done';
  const merge=canMerge(c)?`<button class="btn btn-ok" onclick="doAction('merge_done','${id}')">${mergeLabel}</button>`:'';
  return merge+(skipsMerge?`<button class="btn" title="Mark Done and leave the checkout unmerged" onclick="doAction('force_done','${id}')">Done without merging</button>`:`<button class="btn btn-ok" onclick="doAction('force_done','${id}')">${doneLabel}</button>`);
}
function renderQueueGroup(title, items){
  if(!items.length)return '';
  return `<div class="q-group-title"><span>${esc(title)}</span><span>${items.length}</span></div>`+items.map(c=>{
    const ack=!!c.decision_ack_required;
    const quickLabel=canMerge(c)?(ack?'Ack &amp; Merge':'Merge &amp; Done'):(ack?'Ack &amp; Done':'Done');
    const quickDone=c.status==='needs_review'?`<button class="btn btn-ok" style="padding:2px 6px;font-size:11px" onclick="event.stopPropagation();doAction('${canMerge(c)?'merge_done':'force_done'}','${esc(c.id)}')">✓ ${quickLabel}</button>`:'';
    const blkHint=c.status==='blocked'&&blockedWhy(c)?`<div class="q-meta" style="color:var(--p1)">⏸ ${esc(blockedWhy(c))}</div>`:'';
    const root=`<div class="q-item kind-${esc(c.kind||'CHORE')} ${c.status==='needs_review'?'review':c.priority==='P0'?'p0':c.priority==='P1'?'p1':c.priority==='P2'?'p2':c.priority==='P3'?'p3':'deep'} ${MERGE_PHASES[c.status]?c.status:''} ${c.status==='done'?'done':''} ${c.dimmed?'dimmed':''} ${SELECTED_ID===c.id?'selected':''}" onclick="SELECTED_ID='${esc(c.id)}';renderAll()"><div class="q-item-top"><div style="display:flex;align-items:center;gap:5px">${priorityBadge(c.priority)}<span class="q-id">${esc(c.id)} · ${esc(c.preset)}</span></div>${quickDone}</div><div class="q-title">${esc(c.title)}</div>${blkHint}<div class="q-meta">${statusPill(c)}${overlapBadge(c)}${c.active_provider?`<span>${esc(c.active_provider)}</span>`:''}</div></div>`;
    const children=STATE.cards.filter(ch=>ch.parent_id===c.id).map(ch=>`<div class="q-item q-subcard ${SELECTED_ID===ch.id?'selected':''}" style="margin-left:16px" onclick="SELECTED_ID='${esc(ch.id)}';renderAll()"><div class="q-item-top"><div style="display:flex;align-items:center;gap:5px">${statusPill(ch)}${priorityBadge(ch.priority)}<span class="q-id">${esc(ch.id)}</span></div></div><div class="q-title">${esc(ch.title)}</div></div>`).join('');
    return root+children;
  }).join('');
}
function renderQueue(){
  const el=document.getElementById('queuePane');
  const roots=STATE.cards.filter(c=>!c.parent_id);
  const review=roots.filter(c=>c.status==='needs_review');
  const merging=roots.filter(c=>MERGE_PHASES[c.status]);
  const active=roots.filter(c=>c.status==='running'||c.status==='failed');
  const blocked=roots.filter(c=>c.status==='blocked');
  const done=roots.filter(c=>c.status==='done');
  el.innerHTML=renderQueueGroup('Needs Review',review)+renderQueueGroup('Merge Queue',merging)+renderQueueGroup('Running / Failed',active)+renderQueueGroup('Blocked (OMP paused)',blocked)+renderQueueGroup('Done',done);
}
function decisionsTable(c, res){
  const list=(res&&res.decisions)||c.decisions||[];
  if(!list.length)return '';
  const cards=list.map((d,i)=>{
    const ack=!!d.needs_human_ack;
    return `<div class="decision-card${ack?' needs-ack':''}"><div class="decision-card-head"><code>D${i+1}</code><span class="decision-category">${esc(d.category)}</span><span class="pill ${ack?'pill-p1':'pill-ok'} decision-ack">${ack?'ack req':'ok'}</span></div><div class="decision-card-rows"><span class="decision-card-label">Choice</span><span class="decision-card-value">${esc(d.choice)}</span><span class="decision-card-label">Alternatives</span><span class="decision-card-value">${esc(d.alternatives)}</span><span class="decision-card-label">Reason</span><span class="decision-card-value">${esc(d.reason)}</span><span class="decision-card-label">Risk</span><span class="decision-card-value">${esc(d.risk)}</span></div></div>`;
  }).join('');
  return `<div class="decisions-box"><div class="q-meta" style="font-weight:700">Decisions &amp; Tradeoffs (${list.length})</div>${cards}</div>`;
}
function resultCard(c){
  const res=c.result;if(!res)return '';
  const id=esc(c.id),ui=reportUi(c.id),open=ui.open&&!!c.last_output_path;
  const failed=res.failed||(res.exit_code!==null&&res.exit_code!==0);
  const badge=res.exit_code===null?(failed?'failed':''):`exit ${res.exit_code}`;
  const ackBadge=(res.decision_ack_required||c.decision_ack_required)?'<span class="pill pill-p1">ack required</span>':'';
  const gates=[
    badge?`<span class="pill ${failed?'pill-p0':'pill-ok'}">${esc(badge)}</span>`:'',
    ackBadge,
    res.commit_sha?`<span>commit <code>${esc(res.commit_sha)}</code></span>`:'',
    res.test_cmd?`<span>test <code>${esc(res.test_cmd)}</code></span>`:''
  ].join('');
  let body='',buttons='';
  if(open){
    const key=reportKey(c);
    if(ui.key!==key&&ui.loading!==key)loadReport(c.id,key);
    if(ui.report){
      buttons=`<button class="btn" onclick="toggleRawReport('${id}')">${ui.raw?'Rendered view':'Raw text'}</button>`;
      body=!ui.report.content?'<div class="q-meta">The report is empty.</div>':ui.raw?`<pre class="report-pre">${esc(ui.report.content)}</pre>`:`<div class="md">${ui.report.html}</div>`;
    }else body=`<div class="q-meta">${ui.key===key?'The report could not be loaded.':'Loading report…'}</div>`;
  }
  if(c.last_output_path)buttons+=`<button class="btn" aria-expanded="${open}" title="${esc(c.last_output_path)}" onclick="toggleReport('${id}')">${open?'Hide full report ▾':'Show full report ▸'}</button>`;
  return `<div class="card-box"><div class="result-head"><strong>Result / Review</strong><div class="detail-actions">${buttons}</div></div><div class="result-summary">${res.summary?esc(res.summary):'<span style="color:var(--muted)">No summary provided.</span>'}</div>${gates?`<div class="gates">${gates}</div>`:''}${decisionsTable(c,res)}${res.diff_stat?`<pre class="diff-stat">${esc(res.diff_stat)}</pre>`:''}${body}</div>`;
}
function kindPill(c){const k=esc(c.kind||'CHORE');return `<span class="pill kind-pill kind-${k}">${k}</span>`}
let ACTIVE_VIEW='focus';
let ARCHIVE_FILTER={kind:'',project:'',q:''};
let ARCHIVE_ROWS=[];
function boardStatus(c){if(c.status==='done')return 'done';if(c.status==='blocked')return 'blocked';if(c.status==='needs_review'||c.status==='merging'||c.status==='resolving_conflict')return c.status==='needs_review'?'review':'running';if(c.status==='awaiting_approval')return 'approval';return c.status==='running'||c.status==='failed'?'running':'approval'}
function compactBoardTime(c){const n=Number(c.updated_at||0);if(!n)return '';const d=new Date(n<100000000000?n*1000:n);const pad=v=>String(v).padStart(2,'0');return `${pad(d.getMonth()+1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`}
function compactTime(c){const n=Number(c.updated_at||0);if(!n)return '';const d=new Date(n<100000000000?n*1000:n);const pad=v=>String(v).padStart(2,'0');const short=`${pad(d.getMonth()+1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;return `<span class="q-id" title="${esc(d.toISOString())} · updated ${Math.max(0,Math.floor((Date.now()-d.getTime())/1000))}s ago">${short}</span>`}
function boardCard(c){const k=esc(c.kind||'CHORE');return `<article class="k-card kind-${k}" data-card-id="${esc(c.id)}" onclick="selectFromBoard('${esc(c.id)}')"><div class="k-top"><span class="q-id">${esc(c.id)}</span>${priorityBadge(c.priority)}${kindPill(c)}</div><div class="k-title">${esc(c.title)}</div><div class="k-meta"><span class="k-time">${compactBoardTime(c)}</span>${statusPill(c)}</div></article>`}
function renderBoard(){const el=document.getElementById('boardView');const cols=[['approval','Awaiting Approval'],['running','Running'],['review','Needs Review'],['blocked','Blocked'],['done','Done']];const done=STATE.cards.filter(c=>boardStatus(c)==='done').length;const pct=STATE.cards.length?Math.round(done/STATE.cards.length*100):0;el.innerHTML=`<div class="board-view"><div class="board-progress"><i style="width:${pct}%"></i></div>`+cols.map(([key,label])=>{const cards=STATE.cards.filter(c=>boardStatus(c)===key);return `<section class="k-col" data-column="${key}"><div class="k-col-head"><span>${label}</span><span class="k-count">${cards.length}</span></div>${cards.map(boardCard).join('')||'<div class="q-meta">No cards</div>'}</section>`}).join('')+'</div>'}
function selectFromBoard(id){SELECTED_ID=id;setActiveView('focus')}
async function fetchArchive(){const p=new URLSearchParams();if(ARCHIVE_FILTER.kind)p.set('kind',ARCHIVE_FILTER.kind);if(ARCHIVE_FILTER.project)p.set('project',ARCHIVE_FILTER.project);if(ARCHIVE_FILTER.q)p.set('q',ARCHIVE_FILTER.q);try{const r=await fetch('/api/archive?'+p.toString(),{cache:'no-store'});if(r.ok){const d=await r.json();ARCHIVE_ROWS=d.cards||[]}}catch{ARCHIVE_ROWS=[]}renderHistory()}
function historyTime(c){const n=Number(c.updated_at||0);if(!n)return '—';const d=new Date(n<100000000000?n*1000:n);return d.toLocaleString([],{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})}
function renderHistory(){const el=document.getElementById('historyView');const projects=[...new Set((STATE.projects||[]).map(p=>p.id||p.project_id||p.name).filter(Boolean))];const kinds=['SPIKE','FEAT','BUG','RCA','REVIEW','CHORE'];el.innerHTML=`<div class="history-view"><div class="hist-toolbar"><input id="archiveSearch" type="search" placeholder="Search title, ID, or description" value="${esc(ARCHIVE_FILTER.q)}" oninput="ARCHIVE_FILTER.q=this.value;clearTimeout(window.__archiveTimer);window.__archiveTimer=setTimeout(fetchArchive,180)"><select id="archiveKind" onchange="ARCHIVE_FILTER.kind=this.value;fetchArchive()"><option value="">All kinds</option>${kinds.map(k=>`<option ${ARCHIVE_FILTER.kind===k?'selected':''} value="${k}">${k}</option>`).join('')}</select><select id="archiveProject" onchange="ARCHIVE_FILTER.project=this.value;fetchArchive()"><option value="">All projects</option>${projects.map(p=>`<option ${ARCHIVE_FILTER.project===p?'selected':''} value="${esc(p)}">${esc(p)}</option>`).join('')}</select></div><div class="hist-table-wrap"><table class="hist-table"><thead><tr><th>ID</th><th>Kind</th><th>Title</th><th>Status</th><th>Last Active / Done At</th><th>Commit SHA / PR</th><th>Action</th></tr></thead><tbody>${ARCHIVE_ROWS.map(c=>{const res=c.result||{};const status=c.status==='done'?'Done':'Auto-Archived (72h idle)';return `<tr><td class="q-id">${esc(c.id)}</td><td>${kindPill(c)}</td><td>${esc(c.title)}</td><td>${esc(status)}</td><td>${historyTime(c)}</td><td>${esc(res.commit_sha||'—')}${c.pr_url?` / <a href="${esc(c.pr_url)}" target="_blank">PR</a>`:''}</td><td><button class="hist-link" onclick="openArchiveCard('${esc(c.id)}')">Inspect</button></td></tr>`}).join('')||'<tr><td colspan="7" class="q-meta">No archived cards</td></tr>'}</tbody></table></div></div>`}
function openArchiveCard(id){SELECTED_ID=id;setActiveView('focus');openDrawer(id)}
function setActiveView(view){if(!['focus','board','history'].includes(view))view='focus';ACTIVE_VIEW=view;try{localStorage.setItem('hugin-view',view)}catch{}try{if(typeof location!=="undefined")location.hash=view}catch{}document.querySelectorAll('.view-switcher button').forEach(b=>{if(b.classList&&b.classList.toggle)b.classList.toggle('active',b.dataset.view===view)});['focus','board','history'].forEach(name=>{const el=document.getElementById(name+'View');if(el){if(el.classList&&el.classList.toggle)el.classList.toggle('hidden',view!==name);else el.style.display=view===name?'':'none'}});if(view==='board')renderBoard();if(view==='history'){renderHistory();fetchArchive()}}
function lifecycle(c){const steps=['queued','running','review','done'];let i=c.status==='done'?3:c.status==='needs_review'||c.status==='merging'||c.status==='resolving_conflict'?2:c.status==='running'?1:0;return `<span class="q-meta">${steps.map((s,n)=>`<span class="pill ${n<=i?'pill-deep':'pill-muted'}">${n<i?'✓ ':''}${esc(s)}</span>`).join(' › ')}</span>`}
function renderDetail(){
  const el=document.getElementById('detailPane');
  const prevActive=document.activeElement;
  const savedInput=(prevActive&&el.contains(prevActive)&&prevActive.id&&(prevActive.tagName==='INPUT'||prevActive.tagName==='TEXTAREA'))?{id:prevActive.id,value:prevActive.value,start:prevActive.selectionStart,end:prevActive.selectionEnd}:null;
  const c=STATE.cards.find(x=>x.id===SELECTED_ID)||STATE.cards[0];
  if(!c){el.lastMarkup=null;el.innerHTML='<div style="padding:24px;color:var(--muted)">No cards.</div>';return}
  const tl=(c.timeline||[]).map(t=>`<div class="tl-item ${esc(t.kind)}"><div class="tl-head"><strong>${esc(t.actor)}</strong><span>${compactTime(t)} · trust=${esc(t.trust)}</span></div><div class="tl-text md">${t.text_html||`<p>${esc(t.text)}</p>`}</div></div>`).join('');
  const unblockBox=c.status==='blocked'?`<div class="card-box" style="border-left:3px solid var(--p1)"><div><strong>⏸ Blocked reason:</strong> <span style="white-space:pre-wrap">${esc(blockedWhy(c)||'None')}</span></div><div class="inbox-controls" style="margin-top:8px"><input id="unblockNote" class="comment-in" placeholder="${c.feedback_request?'Answer the question to resume the worker...':'Enter new information to unblock and resume the original OMP session...'}" onkeydown="if(event.key==='Enter')submitUnblock('${esc(c.id)}')" /><button class="btn btn-primary" onclick="submitUnblock('${esc(c.id)}')">Unblock &amp; Resume</button></div></div>`:'';
  const blockForm=BLOCK_OPEN_ID===c.id?`<div class="inbox-card" style="border-left-color:var(--p1)"><div class="inbox-controls"><input id="blockReason" class="comment-in" placeholder="Explain where the card is blocked (this will stop the background OMP worker)..." /><button class="btn btn-warn" onclick="submitBlock('${esc(c.id)}')">Confirm Blocked</button></div></div>`:'';
  const respawnForm=RESPAWN_OPEN_ID===c.id?`<div class="inbox-card" style="border-left-color:var(--accent)"><div class="inbox-controls"><label class="sel-wrap">Preset <select id="respawnPreset">${STATE.presets.map(([v,l])=>`<option value="${esc(v)}" ${v===c.preset?'selected':''}>${esc(l)}</option>`).join('')}</select></label><label class="sel-wrap"><input id="respawnReset" type="checkbox" /> Reset isolation</label><input id="respawnNote" class="comment-in" placeholder="Handoff note..." /><button class="btn btn-primary" onclick="submitRespawn('${esc(c.id)}')">Respawn</button></div></div>`:'';
  const canResume=(c.status==='needs_review'||c.status==='failed');
  const replyBar=canResume?`<div class="reply-bar"><input id="commentInput" class="comment-in" placeholder="Send follow-up instruction and resume worker session..." onkeydown="if(event.key==='Enter')sendComment('${esc(c.id)}')" /><button class="btn btn-primary" onclick="sendComment('${esc(c.id)}')">Send &amp; Resume</button></div>`:'';
  const briefOpen=BRIEF_OPEN.has(c.id);
  const briefClass=c.description_long&&!briefOpen?'brief md brief-clamped':'brief md';
  const brief=c.description?`<div class="${briefClass}">${c.description_html||`<p>${esc(c.description)}</p>`}</div>${c.description_long?`<button class="brief-toggle" aria-expanded="${briefOpen}" onclick="toggleBrief('${esc(c.id)}')">${briefOpen?'Collapse brief ▴':'Show full brief ▾'}</button>`:''}`:'';
  const deepReview=c.status==='needs_review'&&STATE.review_mode!=='off'?`<button class="btn" style="padding:2px 7px;font-size:11px" onclick="event.stopPropagation();doAction('deep_review','${esc(c.id)}')">Deep Review</button>`:'';
  const actionRow=c.status==='done'?doneButtons(c):`${doneButtons(c)}${deepReview}<button class="btn btn-warn" onclick="BLOCK_OPEN_ID=(BLOCK_OPEN_ID==='${esc(c.id)}'?null:'${esc(c.id)}');renderDetail()">⏸ Block</button><button class="btn" onclick="doAction('takeover','${esc(c.id)}')">Take Over (Tern)</button><button class="btn" onclick="RESPAWN_OPEN_ID=(RESPAWN_OPEN_ID==='${esc(c.id)}'?null:'${esc(c.id)}');renderDetail()">Respawn</button>${c.last_output_path?`<button class="btn" onclick="openDrawer('${esc(c.id)}')">Open document ▸</button>`:''}`;
  const blockedClass=c.status==='blocked'?'blocked-card':'';
  const parentChip=c.parent_id?`<button class="pill pill-muted" title="Select parent card" onclick="SELECTED_ID='${esc(c.parent_id)}';renderAll()">Parent: ${esc(c.parent_id)}</button>`:'';
  const originChip=c.origin==='agent_derived'?`<span class="pill pill-p1">agent_derived · ${esc(c.trust)}</span>`:'';
  const depIds=Array.isArray(c.depends_on_ids)&&c.depends_on_ids.length?c.depends_on_ids:(c.depends_on?[c.depends_on]:[]);
  const depChips=depIds.map(did=>{const d=STATE.cards.find(x=>x.id===did);const st=d?d.status:'archived';const cls=st==='done'||st==='archived'?'pill-ok':'pill-p1';return `<button class="pill ${cls}" title="Dependency ${esc(did)} (${esc(st)})" onclick="if(${d?'true':'false'}){SELECTED_ID='${esc(did)}';renderAll()}">dep: ${esc(did)} (${esc(st)})</button>`;}).join('');
  const children=STATE.cards.filter(ch=>ch.parent_id===c.id);
  const subCards=children.length?`<div class="card-box"><div class="q-group-title"><span>Sub-cards (${children.length})</span></div>${children.map(ch=>{const meta=[ch.isolation==='ovnfs_ephemeral'?'ephemeral':'mergeable',ch.origin==='agent_derived'?'agent_derived':'',ch.decision_ack_required?'ack req':''].filter(Boolean).join(' · ');return `<div class="q-item q-subcard ${SELECTED_ID===ch.id?'selected':''}" style="margin:4px 0" onclick="SELECTED_ID='${esc(ch.id)}';renderAll()"><div class="q-item-top"><div style="display:flex;align-items:center;gap:5px">${statusPill(ch)}<span class="q-id">${esc(ch.id)}</span></div><span class="q-meta">${esc(meta)}</span></div><div class="q-title">${esc(ch.title)}</div></div>`;}).join('')}</div>`:'';
  const markup=`<div class="detail-head active-card ${blockedClass}"><div class="detail-meta">${priorityBadge(c.priority)}${kindPill(c)}<span class="q-id">${esc(c.id)}</span>${parentChip}${originChip}${depChips}${compactTime(c)}${lifecycle(c)}</div><div class="detail-title">${esc(c.title)}</div><div class="detail-body">${brief}</div><div class="detail-actions">${actionRow}</div>${blockForm}${respawnForm}</div>${mergeBanner(c)}${unblockBox}${subCards}${resultCard(c)}<div class="detail-body"><div class="timeline"><div class="q-group-title"><span>Activity</span></div>${tl}</div>${replyBar}</div>`;
  // Live polling re-renders constantly: leaving unchanged markup alone keeps scroll and text selection.
  if(el.lastMarkup===markup)return;
  el.lastMarkup=markup;el.innerHTML=markup;
  if(savedInput){const nextEl=document.getElementById(savedInput.id);if(nextEl){nextEl.value=savedInput.value;nextEl.focus({preventScroll:true});if(savedInput.start!==null&&savedInput.end!==null){try{nextEl.setSelectionRange(savedInput.start,savedInput.end)}catch{}}}}
  renderMermaidIn(el);
}
function renderAll(){
  const d=document.getElementById('dndBtn');
  if(d){d.className=STATE.dnd_mode?'btn btn-warn':'btn';d.textContent=STATE.dnd_mode?'🔕 Do Not Disturb (P0 only)':'🔕 Do Not Disturb (P0 only)'}
  updateAttentionProtocol();renderInbox();renderQueue();renderDetail();
  if(ACTIVE_VIEW==='board')renderBoard();
}
const LIVE_REFRESH_SECONDS = 2;
const es=new EventSource('/events');
es.onopen=()=>{const label=document.getElementById('sseLabel');if(label)label.textContent='SSE Connected'};
es.onerror=()=>{const label=document.getElementById('sseLabel');if(label)label.textContent='Live Polling'};
es.addEventListener('state',ev=>{try{const d=JSON.parse(ev.data);if(d.toast)showToast(d.toast)}catch{}refreshState().catch(()=>{})});
initTheme();
document.querySelectorAll('.view-switcher button').forEach(b=>b.addEventListener('click',()=>setActiveView(b.dataset.view)));
if(window.addEventListener)window.addEventListener('hashchange',()=>setActiveView(location.hash.slice(1)));
document.addEventListener('keydown',ev=>{if(ev.key==='Escape')closeDrawer()});
let initialView='focus';let hashView='';try{if(typeof location!=="undefined")hashView=location.hash.slice(1)}catch{}try{initialView=localStorage.getItem('hugin-view')||hashView||'focus'}catch{initialView=hashView||'focus'}
if(hashView)initialView=hashView;
setActiveView(initialView);
refreshState().catch(()=>{});
setInterval(()=>refreshState().catch(()=>{}),LIVE_REFRESH_SECONDS*1000);
</script>
</body>
</html>
"""


def _is_allowed_origin(origin_header: str | None) -> bool:
    if not origin_header:
        return True
    parsed = urlparse(origin_header)
    return parsed.scheme in ("http", "https") and (parsed.hostname in ALLOWED_LOCAL_HOSTS)


class HuginHTTPServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: BoardStore,
        runner: WorkerRunner | None = None,
        config_dir: Path | None = None,
        settings: RuntimeSettings | None = None,
        enable_scheduler: bool = False,
        reconcile_on_start: bool = False,
    ) -> None:
        self.store = store
        self.runner = runner
        self.config_dir = config_dir
        self.settings = settings or load_settings(config_dir)
        self.dnd_mode = False
        self._sub_lock = threading.Lock()
        self._subscribers: list[queue.Queue[str]] = []
        self._stop_event = threading.Event()
        self._sched_thread: threading.Thread | None = None
        if self.runner is not None and self.runner.on_update is None:
            self.runner.on_update = lambda toast: self.broadcast("state", {"toast": toast})
        if reconcile_on_start:
            self.store.reconcile_orphaned_runs()
        super().__init__(server_address, _HuginRequestHandler)
        if enable_scheduler:
            self._sched_thread = threading.Thread(target=self._scheduler_loop, daemon=True, name="hugin-scheduler")
            self._sched_thread.start()

    def _scheduler_loop(self) -> None:
        last_maint = 0.0
        poll = max(0.2, self.settings.scheduler_poll_seconds)
        maint_every = max(10.0, self.settings.maintenance_interval_seconds)
        while not self._stop_event.wait(poll):
            if self.runner is not None:
                dispatched = self.runner.dispatch_unclaimed_running_cards()
                if dispatched > 0:
                    self.broadcast("state", {"toast": f"Dispatched {dispatched} queued card(s)"})
            now = time.monotonic()
            if now - last_maint >= maint_every:
                last_maint = now
                res = self.store.run_maintenance(self.settings)
                if res["archived_done"] > 0 or res["dimmed_blocked"] > 0:
                    self.broadcast("state", {"toast": None})

    def server_close(self) -> None:
        self._stop_event.set()
        super().server_close()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=SSE_SUBSCRIBER_QUEUE_SIZE)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._sub_lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)

    def _card_view(self, card: Card) -> dict[str, Any]:
        tl = self.store.list_timeline(card.id)
        data = card.to_dict(timeline=tl, overlap=self.store.get_overlap_for_card(card.id))
        data["description_html"] = render_markdown(card.description)
        data["description_long"] = (
            len(card.description) > LONG_BRIEF_CHARACTERS or card.description.count("\n") > LONG_BRIEF_LINES
        )
        data["timeline"] = [{**entry.to_dict(), "text_html": render_markdown(entry.text)} for entry in tl]
        data["mergeable"] = self.runner is not None and self.runner.is_mergeable(card)
        data["result"] = result_view(card)
        return data

    def archive(self, *, project: str = "", kind: str = "", query: str = "") -> dict[str, Any]:
        """Finished cards, most recently active first; empty filters match every card."""
        kind = kind.upper()
        needle = query.casefold()
        return {
            "cards": [
                self._card_view(c)
                for c in self.store.list_finished_cards()
                if (not project or c.project_id == project)
                and (not kind or c.kind == kind)
                and (not needle or any(needle in text.casefold() for text in (c.id, c.title, c.description)))
            ]
        }

    def snapshot(self) -> dict[str, Any]:
        preset_specs = load_presets(self.config_dir)
        return {
            "dnd_mode": self.dnd_mode,
            "review_mode": self.settings.review.tier2_mode,
            "cards": [self._card_view(c) for c in self.store.list_cards(include_archived=False)],
            "overrides": self.store.list_overrides(),
            "presets": [[p.name, p.label] for p in preset_specs.values()],
            "prompts": DEFAULT_PROMPTS,
            "isolations": DEFAULT_ISOLATIONS,
            "projects": [project.to_dict() for project in self.store.list_projects()],
            "merge_attempts": MERGE_RESOLVE_ATTEMPTS,
        }


class _HuginRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: HuginHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: HTTPStatus, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_static(self, name: str) -> None:
        content_type = STATIC_ASSETS.get(name)
        if content_type is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})
            return
        raw = (STATIC_DIR / name).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", STATIC_CACHE_CONTROL)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        out: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return out

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            raw = DASHBOARD_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", DASHBOARD_CSP)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path.startswith("/static/"):
            self._send_static(path.removeprefix("/static/"))
            return
        if path == "/api/state":
            self._send_json(HTTPStatus.OK, self.server.snapshot())
            return
        if path == "/api/archive":
            params = {key: values[0] for key, values in parse_qs(url.query).items()}
            self._send_json(
                HTTPStatus.OK,
                self.server.archive(
                    project=params.get("project", ""), kind=params.get("kind", ""), query=params.get("q", "")
                ),
            )
            return
        if path.startswith("/api/output/"):
            cid = path.removeprefix("/api/output/")
            card = self.server.store.get_card(cid)
            if card is None or not card.last_output_path:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "content": ""})
                return
            p = Path(card.last_output_path)
            content = p.read_text(encoding="utf-8") if p.exists() else ""
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "path": str(p), "content": content, "html": render_markdown(content)},
            )
            return
        if path in ("/events", "/api/events"):
            self.close_connection = True
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            q = self.server.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=SSE_KEEPALIVE_SECONDS)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.server.unsubscribe(q)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})

    def do_POST(self) -> None:
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "message": "disallowed origin"})
            return

        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        store = self.server.store
        extra_resp: dict[str, Any] = {}
        try:
            if path == "/api/cards":
                card = store.create_card(
                    title=str(body["title"]),
                    description=str(body.get("description", "")),
                    workspace_dir=str(body.get("workspace_dir", "")),
                    project_id=str(body["project_id"]) if body.get("project_id") is not None else None,
                    project=str(body["project"]) if body.get("project") is not None else None,
                    project_key=str(body["project_key"]) if body.get("project_key") is not None else None,
                    project_prefix=str(body["project_prefix"]) if body.get("project_prefix") is not None else None,
                    prefix=str(body["prefix"]) if body.get("prefix") is not None else None,
                    priority=Priority(str(body.get("priority", "P1"))),
                    status=CardStatus(str(body.get("status", "awaiting_approval"))),
                    preset=str(body.get("preset", "standard")),
                    inject_prompt=str(body.get("inject_prompt", "prompts/implement.md")),
                    isolation=str(body.get("isolation", "ovnfs_mergeable")),
                )
                extra_resp["card"] = card.to_dict()
                self.server.broadcast("state", {"toast": f"Created {card.id}"})
            elif path == "/api/approve":
                cid = str(body["card_id"])
                store.approve_card(
                    card_id=cid,
                    preset=body.get("preset"),
                    inject_prompt=body.get("inject_prompt"),
                    isolation=body.get("isolation"),
                    comment=str(body.get("comment", "")),
                )
                self.server.broadcast("state", {"toast": f"{cid} approved"})
                if self.server.runner is not None:
                    self.server.runner.dispatch(cid)
            elif path == "/api/reject":
                cid = str(body["card_id"])
                if self.server.runner is not None:
                    self.server.runner.reject_card(cid, comment=str(body.get("comment", "")))
                else:
                    rejected = store.reject_card(cid, comment=str(body.get("comment", "")))
                    notify_human(self.server.settings.notify_cmd, rejected)
                self.server.broadcast("state", {"toast": f"{cid} rejected"})
            elif path == "/api/comment":
                cid = str(body["card_id"])
                text = str(body["text"])
                commented = store.get_card(cid)
                if commented is not None and (
                    commented.awaiting_decision
                    or commented.status in (CardStatus.NEEDS_REVIEW, CardStatus.FAILED, CardStatus.BLOCKED)
                ):
                    if self.server.runner is not None:
                        self.server.runner.unblock_card(cid, note=text)
                    else:
                        store.unblock_card(cid, note=text)
                    self.server.broadcast("state", {"toast": f"{cid} resumed with follow-up"})
                else:
                    raise ValueError(f"{cid} is not awaiting reply or resumable")
            elif path == "/api/action":
                kind = str(body.get("kind", ""))
                cid = str(body.get("card_id", ""))
                if kind == "toggle_dnd":
                    self.server.dnd_mode = not self.server.dnd_mode
                    self.server.broadcast("state", {"toast": "DND toggled"})
                elif kind in ("force_done", "accept_done"):
                    if self.server.runner is not None:
                        self.server.runner.complete_card(cid, note=str(body.get("note", "")))
                    else:
                        store.force_done(cid, note=str(body.get("note", "")))
                    self.server.broadcast("state", {"toast": f"{cid} Done"})
                elif kind == "merge_done":
                    if self.server.runner is None:
                        raise ValueError("merging needs a worker runner")
                    self.server.runner.merge_card(cid)
                    self.server.broadcast("state", {"toast": f"{cid} queued for merge"})
                elif kind == "block":
                    reason = str(body.get("reason", "Blocked by human"))
                    if self.server.runner is not None:
                        self.server.runner.block_card(cid, reason=reason)
                    else:
                        blocked = store.block_card(cid, reason=reason)
                        notify_human(self.server.settings.notify_cmd, blocked)
                    self.server.broadcast("state", {"toast": f"{cid} Blocked (omp stopped)"})
                elif kind == "unblock":
                    note = str(body.get("note", "Continue"))
                    if self.server.runner is not None:
                        self.server.runner.unblock_card(cid, note=note)
                    else:
                        store.unblock_card(cid, note=note)
                    self.server.broadcast("state", {"toast": f"{cid} Unblocked & resumed"})
                elif kind == "stop":
                    if self.server.runner is not None:
                        self.server.runner.stop_worker(cid)
                    self.server.broadcast("state", {"toast": f"{cid} stopped"})
                elif kind == "deep_review":
                    parent = store.get_card(cid)
                    if parent is None:
                        raise ValueError(f"card {cid} not found")
                    if parent.status != CardStatus.NEEDS_REVIEW:
                        raise ValueError(f"card {cid} is not ready for review")
                    review = self.server.settings.review
                    if review.tier2_mode == "off":
                        raise ValueError("review.tier2_mode is off")
                    commit = parent.evidence.commit_sha if parent.evidence is not None else ""
                    checkout = parent.active_checkout_path or parent.workspace_dir
                    source = " | ".join(part for part in (
                        f"branch: {parent.title}",
                        f"commit: {commit}" if commit else "",
                        f"checkout: {checkout}" if checkout else "",
                    ) if part)
                    child = store.create_card(
                        title=f"Deep review: {parent.title}",
                        description=f"Read-only review child of {parent.id}. Review the parent branch/PR/commit/checkout. {source}",
                        workspace_dir=checkout,
                        project_id=parent.project_id,
                        project_prefix=parent.project_prefix,
                        priority=Priority.DEEP,
                        lane=parent.lane,
                        status=CardStatus.RUNNING,
                        parent_id=parent.id,
                        preset=review.tier2_preset,
                        inject_prompt="prompts/review.md",
                        isolation="ovnfs_ephemeral",
                        origin="user_direct",
                    )
                    if self.server.runner is not None:
                        self.server.runner.dispatch(child.id)
                    extra_resp["child_card_id"] = child.id
                    self.server.broadcast("state", {"toast": f"Deep review created: {child.id}"})
                elif kind == "respawn":
                    new_preset = body.get("preset")
                    reset_ovnfs = bool(body.get("reset_ovnfs", False))
                    note = str(body.get("note", ""))
                    if self.server.runner is not None:
                        self.server.runner.respawn(
                            cid, new_preset=new_preset, reset_ovnfs=reset_ovnfs, note=note
                        )
                    else:
                        handoff = build_attempt_handoff(
                            store, card_id=cid, new_preset=new_preset, reset_ovnfs=reset_ovnfs, human_note=note
                        )
                        store.respawn_card(card_id=cid, new_preset=new_preset, reset_ovnfs=reset_ovnfs, handoff=handoff)
                    self.server.broadcast("state", {"toast": f"{cid} respawned"})
                elif kind == "takeover":
                    if self.server.runner is not None:
                        res = self.server.runner.takeover_card(cid)
                        extra_resp["takeover"] = res
                        self.server.broadcast("state", {"toast": f"Takeover ({res['mode']})"})
                    else:
                        target_card = store.get_card(cid)
                        if target_card is None:
                            raise ValueError(f"card {cid} not found")
                        cmd = f"omp --resume={target_card.session_id}"
                        store.append_timeline(cid, kind="human", actor="You (Takeover)", text=cmd, trust=TrustLevel.HIGH)
                        extra_resp["takeover"] = {"mode": "command_only", "command": cmd}
                        self.server.broadcast("state", {"toast": cmd})
                elif kind == "create":
                    card = store.create_card(
                        title=str(body["title"]),
                        description=str(body.get("description", "")),
                        workspace_dir=str(body.get("workspace_dir", "")),
                        priority=Priority(str(body.get("priority", "P1"))),
                        status=CardStatus(str(body.get("status", "awaiting_approval"))),
                    )
                    extra_resp["card"] = card.to_dict()
                    self.server.broadcast("state", {"toast": f"Created {card.id}"})
                else:
                    raise ValueError(f"unknown action {kind}")
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})
                return
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        self._send_json(HTTPStatus.OK, {"ok": True, **extra_resp})
