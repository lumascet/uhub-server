#!/usr/bin/env python3
"""
uhub_server.py  --  USB hub power-control server (runs on the Proxmox HOST)

Exposes uhubctl over a token-authenticated HTTPS REST API so a Windows VM
(or any client) can list and power-cycle ports on smart (ppps) USB hubs.

Endpoints
    GET  /ports              -> list all switchable ports on all ppps hubs
    POST /ports/action       -> perform off/on/cycle/toggle on a port
    GET  /health             -> liveness check (no auth)
    POST /mcp                -> MCP server (Streamable HTTP) for AI agents

Auth: every request except /health must send  Authorization: Bearer <token>

Requires: uhubctl installed on this host. Python 3.8+, stdlib only.
"""

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VALID_ACTIONS = {"off", "on", "cycle", "toggle"}

# ---------------------------------------------------------------------------
# uhubctl wrappers
# ---------------------------------------------------------------------------

def run_uhubctl(args, timeout=30):
    """Run uhubctl with the given arg list, return (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(
            ["uhubctl", *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", "uhubctl not found on host (is it installed and on PATH?)"
    except subprocess.TimeoutExpired:
        return 124, "", "uhubctl timed out"


# Matches: "Current status for hub 3-6.4 [2109:2817 VIA Labs ... 4 ports, ppps]"
HUB_RE = re.compile(
    r"Current status for hub (?P<loc>\S+) \[(?P<vidpid>[0-9a-fA-F]{4}:[0-9a-fA-F]{4})"
    r"\s+(?P<desc>.*?)\]"
)
# Matches: "  Port 3: 0503 power highspeed enable connect [0403:6010 Xilinx ...]"
PORT_RE = re.compile(
    r"^\s*Port (?P<port>\d+):\s+(?P<status>[0-9a-fA-F]{4})\s+(?P<flags>.*?)"
    r"(?:\s*\[(?P<dev_vidpid>[0-9a-fA-F]{4}:[0-9a-fA-F]{4})(?:\s+(?P<dev_desc>.*?))?\])?\s*$"
)


def _split_serial(desc):
    """uhubctl appends the USB iSerial as the trailing token of the description.
    Return (clean_description, serial_or_None). Heuristic: the last token counts
    as a serial if it's a single alphanumeric run of >=4 chars and the desc has
    more than one token (so a one-word name isn't mistaken for a serial)."""
    desc = (desc or "").strip()
    if not desc:
        return "", None
    parts = desc.split()
    if len(parts) >= 2 and re.fullmatch(r"[A-Za-z0-9._-]{4,}", parts[-1]):
        return " ".join(parts[:-1]).strip(), parts[-1]
    return desc, None


def _device_from_match(pm):
    vidpid = pm.group("dev_vidpid")
    if not vidpid:
        return None
    name, serial = _split_serial(pm.group("dev_desc"))
    return {
        "vidpid": vidpid,
        "description": name,
        "serial": serial,
        # Stable per-unit key: VID:PID@serial, or just VID:PID if no serial.
        "key": f"{vidpid}@{serial}" if serial else vidpid,
    }


def parse_status(stdout):
    """Parse `uhubctl` status output into a list of hubs with their ports."""
    hubs = []
    current = None
    for line in stdout.splitlines():
        m = HUB_RE.search(line)
        if m:
            # Only keep hubs that advertise per-port power switching (ppps)
            if "ppps" not in line:
                current = None
                continue
            current = {
                "location": m.group("loc"),
                "hub": m.group("vidpid"),
                "description": m.group("desc").strip(),
                "ports": [],
            }
            hubs.append(current)
            continue
        if current is None:
            continue
        pm = PORT_RE.match(line)
        if pm:
            current["ports"].append({
                "port": int(pm.group("port")),
                "status": pm.group("status"),
                "flags": pm.group("flags").strip(),
                "device": _device_from_match(pm),
            })
    return hubs


def list_ports():
    rc, out, err = run_uhubctl([])
    if rc != 0 and not out:
        return None, err or "uhubctl failed"
    return parse_status(out), None


def do_action(location, port, action, delay=None):
    if action not in VALID_ACTIONS:
        return None, f"invalid action '{action}'"
    # Validate location/port shape to avoid passing junk to a subprocess.
    if not re.fullmatch(r"[0-9]+-[0-9.]+", str(location)):
        return None, f"invalid hub location '{location}'"
    if not re.fullmatch(r"[0-9]+", str(port)):
        return None, f"invalid port '{port}'"
    args = ["-l", str(location), "-p", str(port), "-a", action]
    if delay is not None:
        if not re.fullmatch(r"[0-9]+", str(delay)):
            return None, f"invalid delay '{delay}'"
        args += ["-d", str(delay)]
    rc, out, err = run_uhubctl(args)
    if rc != 0:
        return None, err or out or f"uhubctl exited {rc}"
    return out, None


# ---------------------------------------------------------------------------
# Labels (persisted to a JSON file on the host)
#   Two namespaces:
#     "ports"   keyed by  hub:port        e.g. "3-6.4:3"   -> slot label
#     "devices" keyed by  VID:PID@serial  e.g. "0403:6010@TE0000955165" -> unit label
# ---------------------------------------------------------------------------

# Default to a file alongside this script, not the process CWD (which is often /).
LABELS_PATH = os.environ.get(
    "UHUB_LABELS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "uhub_labels.json"),
)
_PORT_KEY_RE = re.compile(r"^[0-9]+-[0-9.]+:[0-9]+$")          # 3-6.4:3
_DEV_KEY_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}(@[A-Za-z0-9._-]{1,64})?$")


def load_labels():
    """Return {"ports": {...}, "devices": {...}}.
    Accepts the old flat format (a bare dict of port labels) for compatibility."""
    try:
        with open(LABELS_PATH, "r") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError, json.JSONDecodeError):
        return {"ports": {}, "devices": {}}
    if not isinstance(data, dict):
        return {"ports": {}, "devices": {}}
    if "ports" in data or "devices" in data:
        return {
            "ports": dict(data.get("ports") or {}),
            "devices": dict(data.get("devices") or {}),
        }
    # Legacy flat file: every key was a port label.
    return {"ports": dict(data), "devices": {}}


def save_labels(labels):
    tmp = LABELS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(labels, f, indent=2, sort_keys=True)
    os.replace(tmp, LABELS_PATH)


def set_label(scope, key, text):
    """scope is 'port' or 'device'. Empty text deletes the label."""
    if scope == "port":
        if not _PORT_KEY_RE.match(key):
            return None, f"invalid port key '{key}'"
        bucket = "ports"
    elif scope == "device":
        if not _DEV_KEY_RE.match(key):
            return None, f"invalid device key '{key}'"
        bucket = "devices"
    else:
        return None, f"invalid scope '{scope}'"
    text = str(text or "").strip()[:80]
    labels = load_labels()
    if text:
        labels[bucket][key] = text
    else:
        labels[bucket].pop(key, None)
    save_labels(labels)
    return labels, None


GUI_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>USB Hub Power Control</title>
<style>
  :root {
    --bg: #0e1014;
    --panel: #171a21;
    --panel-edge: #242a35;
    --rail: #0a0c10;
    --ink: #e6e9ef;
    --ink-dim: #8a93a4;
    --ink-faint: #5a6376;
    --lamp-on: #38e07b;
    --lamp-on-glow: rgba(56, 224, 123, 0.55);
    --lamp-off: #46506280;
    --lamp-link: #4aa8ff;
    --lamp-link-glow: rgba(74, 168, 255, 0.5);
    --amber: #f5a623;
    --danger: #ff5c5c;
    --accent: #4aa8ff;
    --mono: ui-monospace, "SF Mono", "JetBrains Mono", "Cascadia Code", Menlo, Consolas, monospace;
    --sans: "Inter", system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  body {
    background:
      radial-gradient(1200px 600px at 50% -10%, #1a1f29 0%, var(--bg) 60%);
    color: var(--ink);
    font-family: var(--sans);
    min-height: 100vh;
    padding: 28px 18px 60px;
    -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 860px; margin: 0 auto; }

  header.masthead {
    display: flex; align-items: baseline; gap: 14px;
    padding-bottom: 18px; margin-bottom: 22px;
    border-bottom: 1px solid var(--panel-edge);
  }
  .mark {
    font-family: var(--mono); font-size: 12px; letter-spacing: 0.28em;
    color: var(--ink-faint); text-transform: uppercase;
  }
  h1 {
    font-size: 19px; font-weight: 600; letter-spacing: -0.01em; margin: 0;
  }
  h1 .sub { color: var(--ink-dim); font-weight: 400; }
  .conn {
    margin-left: auto; font-family: var(--mono); font-size: 11px;
    color: var(--ink-faint); display: flex; align-items: center; gap: 7px;
  }
  .conn .dot {
    width: 7px; height: 7px; border-radius: 50%;
    background: var(--ink-faint);
  }
  .conn.ok .dot { background: var(--lamp-on); box-shadow: 0 0 8px var(--lamp-on-glow); }
  .conn.bad .dot { background: var(--danger); box-shadow: 0 0 8px rgba(255,92,92,.5); }

  /* Gate / token prompt */
  .gate {
    max-width: 420px; margin: 8vh auto 0;
    background: var(--panel); border: 1px solid var(--panel-edge);
    border-radius: 14px; padding: 28px 26px;
  }
  .gate h2 { margin: 0 0 6px; font-size: 16px; }
  .gate p { margin: 0 0 18px; color: var(--ink-dim); font-size: 13px; line-height: 1.5; }
  .gate label { display: block; font-size: 11px; letter-spacing: .12em;
    text-transform: uppercase; color: var(--ink-faint); margin-bottom: 7px; }
  input[type=password], input[type=text] {
    width: 100%; background: var(--rail); border: 1px solid var(--panel-edge);
    border-radius: 9px; padding: 11px 12px; color: var(--ink);
    font-family: var(--mono); font-size: 13px; outline: none;
  }
  input:focus { border-color: var(--accent); }
  .gate button { margin-top: 16px; width: 100%; }

  button {
    font-family: var(--sans); font-weight: 550; font-size: 13px;
    border: 1px solid var(--panel-edge); background: #1e232c; color: var(--ink);
    border-radius: 9px; padding: 9px 14px; cursor: pointer;
    transition: border-color .12s, background .12s, transform .04s;
  }
  button:hover { border-color: #36404e; background: #232a34; }
  button:active { transform: translateY(1px); }
  button.primary { background: var(--accent); border-color: var(--accent); color: #06121f; }
  button.primary:hover { background: #5fb4ff; }
  button:disabled { opacity: .45; cursor: not-allowed; }

  .toolbar { display: flex; align-items: center; gap: 10px; margin-bottom: 16px; }
  .toolbar .spacer { flex: 1; }
  .seg { display: inline-flex; border: 1px solid var(--panel-edge); border-radius: 9px; overflow: hidden; }
  .seg-btn {
    border: none; border-radius: 0; background: transparent; color: var(--ink-dim);
    padding: 7px 13px; font-size: 12px; font-weight: 500;
  }
  .seg-btn:hover { background: #1a1f27; color: var(--ink); }
  .seg-btn.active { background: var(--accent); color: #06121f; }
  .seg-btn.active:hover { background: var(--accent); }
  .ghost { background: transparent; border-color: transparent; color: var(--ink-dim); }
  .ghost:hover { background: #1a1f27; color: var(--ink); }

  /* Hub group */
  .hub { margin-bottom: 20px; }
  .hub-head {
    display: flex; align-items: baseline; gap: 10px;
    padding: 0 4px 9px; margin-bottom: 2px;
  }
  .hub-loc {
    font-family: var(--mono); font-size: 13px; color: var(--accent);
    font-weight: 600;
  }
  .hub-desc { font-size: 12px; color: var(--ink-dim); }
  .hub-tag {
    margin-left: auto; font-family: var(--mono); font-size: 10px;
    letter-spacing: .1em; color: var(--ink-faint);
    border: 1px solid var(--panel-edge); border-radius: 5px; padding: 2px 6px;
  }

  .rack {
    background: var(--panel); border: 1px solid var(--panel-edge);
    border-radius: 12px; overflow: hidden;
  }
  .port {
    display: grid;
    grid-template-columns: 40px 1fr auto;
    align-items: center; gap: 14px;
    padding: 13px 16px;
    border-bottom: 1px solid #1d222b;
  }
  .port:last-child { border-bottom: 0; }

  .lamp-cell { display: flex; align-items: center; gap: 0; }
  .lamp {
    width: 11px; height: 11px; border-radius: 50%;
    background: var(--lamp-off);
    position: relative;
  }
  .port.powered .lamp { background: var(--lamp-on); box-shadow: 0 0 10px var(--lamp-on-glow); }
  .port.linked  .lamp { background: var(--lamp-link); box-shadow: 0 0 10px var(--lamp-link-glow); }
  .port.off     .lamp { background: var(--lamp-off); box-shadow: none; }
  .pnum {
    font-family: var(--mono); font-size: 12px; color: var(--ink-faint);
    margin-left: 9px;
  }
  /* Label view: big port number, leftmost, then the lamp, then the text. */
  .port.has-num { grid-template-columns: 46px 22px 1fr auto; }
  .pnum-big {
    font-family: var(--mono); font-size: 22px; font-weight: 700;
    color: var(--ink); text-align: center; line-height: 1;
  }

  .meta { min-width: 0; }
  .dev-name {
    font-size: 13.5px; font-weight: 500; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis;
    display: flex; align-items: center; gap: 7px;
  }
  .dev-name.empty { color: var(--ink-faint); font-weight: 400; font-style: italic; }
  .tag-label {
    font-family: var(--mono); font-size: 9px; letter-spacing: .08em;
    text-transform: uppercase; color: var(--accent);
    border: 1px solid #2c4a5e; border-radius: 4px; padding: 1px 5px;
    font-weight: 600; flex: none;
  }
  .slot-chip {
    color: var(--amber); border: 1px solid #4a3a18; border-radius: 4px;
    padding: 0 5px;
  }
  .loc-ref { color: var(--accent); }
  .edit {
    border: none; background: none; color: var(--ink-faint);
    cursor: pointer; padding: 2px 4px; font-size: 12px; line-height: 1;
    border-radius: 5px; flex: none; opacity: 0; transition: opacity .12s, color .12s;
  }
  .port:hover .edit { opacity: 1; }
  .edit:hover { color: var(--accent); background: #1a2630; }
  .edit.slot:hover { color: var(--amber); background: #2a2010; }
  .edit i { font-style: normal; }
  .edit .pin { font-size: 13px; }
  .dev-sub {
    font-family: var(--mono); font-size: 11px; color: var(--ink-dim);
    margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .dev-sub .vid { color: var(--amber); }

  .actions { display: flex; gap: 7px; }
  .actions button { padding: 7px 11px; font-size: 12px; }
  .btn-cycle { border-color: #2c4a5e; }
  .btn-cycle:hover { border-color: var(--accent); }
  .btn-off:hover { border-color: var(--danger); color: var(--danger); }

  .busy { pointer-events: none; opacity: .5; }

  #toast {
    position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%) translateY(20px);
    background: #1d2530; border: 1px solid var(--panel-edge);
    color: var(--ink); font-size: 13px; padding: 11px 16px; border-radius: 10px;
    opacity: 0; transition: opacity .2s, transform .2s; pointer-events: none;
    max-width: 90vw;
  }
  #toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  #toast.err { border-color: var(--danger); }

  .empty-state { text-align: center; color: var(--ink-dim); padding: 40px 0; font-size: 14px; }
  .hidden { display: none !important; }

  @media (max-width: 560px) {
    .port { grid-template-columns: 34px 1fr; }
    .actions { grid-column: 1 / -1; justify-content: flex-end; padding-top: 4px; }
  }
</style>
</head>
<body>

<!-- TOKEN GATE -->
<div id="gate" class="gate">
  <h2>Authenticate</h2>
  <p>Enter the access token to control the hub. It's kept only in this browser tab.</p>
  <label for="tok">Access token</label>
  <input id="tok" type="password" autocomplete="off" spellcheck="false" placeholder="••••••••••••••••">
  <button class="primary" onclick="unlock()">Connect</button>
</div>

<!-- MAIN -->
<div id="app" class="wrap hidden">
  <header class="masthead">
    <span class="mark">UHUB</span>
    <h1>Power Control <span class="sub">/ per-port switching</span></h1>
    <div id="conn" class="conn"><span class="dot"></span><span id="connText">idle</span></div>
  </header>

  <div class="toolbar">
    <button class="primary" onclick="refresh()">Refresh</button>
    <span id="count" style="font-size:12px;color:var(--ink-dim)"></span>
    <span class="spacer"></span>
    <div class="seg" role="group" aria-label="View mode">
      <button id="seg-hub" class="seg-btn active" onclick="setView('hub')">By hub</button>
      <button id="seg-label" class="seg-btn" onclick="setView('label')">By label</button>
    </div>
    <button class="ghost" onclick="lock()">Lock</button>
  </div>

  <div id="hubs"></div>
</div>

<div id="toast"></div>

<script>
const LAMP = { };
let LABELS = {};
let HUBS = [];
let VIEW = sessionStorage.getItem("uhub_view") || "hub";
let TOKEN = sessionStorage.getItem("uhub_token") || null;

function setConn(state, text) {
  const c = document.getElementById("conn");
  c.className = "conn " + state;
  document.getElementById("connText").textContent = text;
}

function toast(msg, isErr) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "show" + (isErr ? " err" : "");
  clearTimeout(t._t);
  t._t = setTimeout(() => { t.className = ""; }, 3200);
}

async function api(method, path, body) {
  const opts = { method, headers: { "Authorization": "Bearer " + TOKEN } };
  if (body) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const res = await fetch(path, opts);
  if (res.status === 401) { lock(); throw new Error("Unauthorized — check token"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

function unlock() {
  const v = document.getElementById("tok").value.trim();
  if (!v) return;
  TOKEN = v;
  sessionStorage.setItem("uhub_token", v);
  showApp();
  refresh();
}
function lock() {
  TOKEN = null;
  sessionStorage.removeItem("uhub_token");
  document.getElementById("app").classList.add("hidden");
  document.getElementById("gate").classList.remove("hidden");
  document.getElementById("tok").value = "";
  setConn("", "idle");
}
function showApp() {
  document.getElementById("gate").classList.add("hidden");
  document.getElementById("app").classList.remove("hidden");
}

// Classify a port's lamp state from its flags string.
function portState(p) {
  const f = (p.flags || "").toLowerCase();
  if (!f.includes("power")) return "off";
  if (f.includes("connect")) return "linked";
  return "powered";
}

function buildRow(hub, p, bigLabel) {
  const st = portState(p);
  const dev = p.device;
  const pkey = hub.location + ":" + p.port;
  const portLabel = (LABELS.ports || {})[pkey] || "";
  const devLabel = dev ? ((LABELS.devices || {})[dev.key] || "") : "";

  // Headline: device label > device description > VID:PID > "empty"
  let headline, headlineCls = "", headTag = "";
  if (devLabel) { headline = devLabel; headTag = "device"; }
  else if (dev && dev.description) { headline = dev.description; }
  else if (dev) { headline = dev.vidpid; }
  else { headline = "— empty —"; headlineCls = "empty"; }

  // Sub-line pieces
  const subBits = [];
  subBits.push('<span class="loc-ref">' + esc(hub.location) + '</span>');
  if (dev) subBits.push('<span class="vid">' + esc(dev.vidpid) + '</span>');
  if (dev && dev.serial) subBits.push('sn ' + esc(dev.serial));
  subBits.push("port " + p.port);
  if (portLabel) subBits.push('<span class="slot-chip">' + esc(portLabel) + '</span>');
  subBits.push(esc(p.flags));
  if (dev && dev.description && devLabel) subBits.push(esc(dev.description));

  const devEditBtn = dev
    ? `<button class="edit" title="Edit device label (follows this unit)"
         onclick="editDevice('${dev.key}', this)" data-cur="${esc(devLabel)}"><i>✎</i></button>`
    : "";

  const row = document.createElement("div");
  row.className = "port " + st + (bigLabel ? " has-num" : "");
  row.dataset.loc = hub.location;
  row.dataset.port = p.port;
  row.innerHTML = `
    ${bigLabel ? '<div class="pnum-big">' + esc(bigLabel) + '</div>' : ''}
    <div class="lamp-cell"><span class="lamp"></span></div>
    <div class="meta">
      <div class="dev-name ${headlineCls}">
        ${headTag ? '<span class="tag-label">' + headTag + '</span> ' : ''}${esc(headline)}
        ${devEditBtn}
        <button class="edit slot" title="Edit port label (stays with this slot)"
          onclick="editPort('${hub.location}',${p.port}, this)" data-cur="${esc(portLabel)}"><i class="pin">⌖</i></button>
      </div>
      <div class="dev-sub">${subBits.join(" · ")}</div>
    </div>
    <div class="actions">
      <button class="btn-cycle" onclick="act(this,'${hub.location}',${p.port},'cycle')">Cycle</button>
      <button class="btn-on" onclick="act(this,'${hub.location}',${p.port},'on')">On</button>
      <button class="btn-off" onclick="act(this,'${hub.location}',${p.port},'off')">Off</button>
    </div>`;
  return row;
}

function renderHubs(hubs) {
  const root = document.getElementById("hubs");
  root.innerHTML = "";
  let total = 0;
  if (!hubs.length) {
    root.innerHTML = '<div class="empty-state">No switchable hubs reported by the host.</div>';
    document.getElementById("count").textContent = "";
    return;
  }
  const labels = (LABELS.ports || {});
  for (const hub of hubs) {
    total += hub.ports.length;
    const sec = document.createElement("div");
    sec.className = "hub";
    sec.innerHTML = `
      <div class="hub-head">
        <span class="hub-loc">${esc(hub.location)}</span>
        <span class="hub-desc">${esc(hub.description)}</span>
        <span class="hub-tag">${esc(hub.hub)}</span>
      </div>
      <div class="rack"></div>`;
    const rack = sec.querySelector(".rack");
    // Order by the port label (numeric-aware, so "10" sorts after "9"), not by
    // the hardware port. Unlabeled ports keep hardware order and go last.
    const ports = hub.ports.slice().sort((a, b) => {
      const la = labels[hub.location + ":" + a.port] || "";
      const lb = labels[hub.location + ":" + b.port] || "";
      if (la && lb) return la.localeCompare(lb, undefined, { numeric: true, sensitivity: "base" });
      if (la) return -1;
      if (lb) return 1;
      return a.port - b.port;
    });
    for (const p of ports) rack.appendChild(buildRow(hub, p));
    root.appendChild(sec);
  }
  document.getElementById("count").textContent = total + " ports across " + hubs.length + " hubs";
}

function renderByLabel(hubs) {
  const root = document.getElementById("hubs");
  root.innerHTML = "";
  const ports = (LABELS.ports || {});
  // Collect only ports that have a port (slot) label.
  const rows = [];
  for (const hub of hubs) {
    for (const p of hub.ports) {
      const lbl = ports[hub.location + ":" + p.port];
      if (lbl) rows.push({ hub, p, lbl });
    }
  }
  rows.sort((a, b) => a.lbl.localeCompare(b.lbl, undefined, { numeric: true, sensitivity: "base" }));
  if (!rows.length) {
    root.innerHTML = '<div class="empty-state">No labeled ports yet. Switch to "By hub" and click the ⌖ on a port to give it a label.</div>';
    document.getElementById("count").textContent = "";
    return;
  }
  const rack = document.createElement("div");
  rack.className = "rack";
  for (const r of rows) rack.appendChild(buildRow(r.hub, r.p, r.lbl));
  root.appendChild(rack);
  document.getElementById("count").textContent =
    rows.length + " labeled port" + (rows.length === 1 ? "" : "s");
}

function render() {
  if (VIEW === "label") renderByLabel(HUBS);
  else renderHubs(HUBS);
}

function setView(v) {
  VIEW = v;
  sessionStorage.setItem("uhub_view", v);
  document.getElementById("seg-hub").classList.toggle("active", v === "hub");
  document.getElementById("seg-label").classList.toggle("active", v === "label");
  render();
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function refresh() {
  setConn("", "loading…");
  try {
    const data = await api("GET", "/ports");
    LABELS = data.labels || {};
    HUBS = data.hubs || [];
    render();
    setConn("ok", "connected");
  } catch (e) {
    setConn("bad", "error");
    toast(e.message, true);
  }
}

async function editPort(location, port, btn) {
  const current = btn ? btn.getAttribute("data-cur") : "";
  const next = window.prompt(
    "Port (slot) label for hub " + location + " port " + port +
    "\nStays with this physical slot. Leave blank to clear:", current);
  if (next === null) return;
  await saveLabel({ scope: "port", location, port, label: next }, next);
}

async function editDevice(key, btn) {
  const current = btn ? btn.getAttribute("data-cur") : "";
  const next = window.prompt(
    "Device label for " + key +
    "\nFollows this unit wherever it's plugged. Leave blank to clear:", current);
  if (next === null) return;
  await saveLabel({ scope: "device", key, label: next }, next);
}

async function saveLabel(body, next) {
  try {
    const data = await api("POST", "/labels", body);
    LABELS = data.labels || {};
    refresh();
    toast(next.trim() ? "Label saved" : "Label cleared");
  } catch (e) {
    toast(e.message, true);
  }
}

async function act(btn, location, port, action) {
  const row = btn.closest(".port");
  row.classList.add("busy");
  const delay = action === "cycle" ? 2 : undefined;
  try {
    await api("POST", "/ports/action", { location, port, action, delay });
    toast(`Port ${port} on ${location}: ${action} sent`);
    setTimeout(refresh, action === "cycle" ? 2600 : 600);
  } catch (e) {
    toast(e.message, true);
    row.classList.remove("busy");
  }
}

// boot
setView(VIEW);
if (TOKEN) { showApp(); refresh(); }
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# MCP (Model Context Protocol) endpoint  --  POST /mcp
#   Streamable-HTTP transport, stateless, plain JSON responses (no SSE).
#   Same bearer token as the REST API. Lets AI agents (e.g. Claude Code) list
#   and power-cycle ports by their labels.
# ---------------------------------------------------------------------------

MCP_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_SERVER_INFO = {"name": "uhub", "version": "1.1.0"}
MCP_INSTRUCTIONS = (
    "Controls power on smart USB hubs attached to the lab host. Call list_ports "
    "first. Ports are addressed by hub 'location' + 'port', or by a label "
    "(port slot label such as '3', or device label such as 'XILINX DEBUGGER'). "
    "Use action 'cycle' to reset a stuck device. Ports that feed a downstream "
    "hub are protected: switching them cuts power to everything behind them, "
    "so they need force=true and should only be touched if the user asks."
)

_TARGET_PROPS = {
    "label": {"type": "string",
              "description": "Port slot label (e.g. '3') or device label (e.g. 'XILINX DEBUGGER'). "
                             "Alternative to location+port."},
    "location": {"type": "string", "description": "Hub location, e.g. '3-4.3.4'."},
    "port": {"type": "integer", "minimum": 1, "description": "Port number on that hub."},
}

MCP_TOOLS = [
    {
        "name": "list_ports",
        "title": "List USB hub ports",
        "description": "List every switchable port on all smart USB hubs with power state, the "
                       "connected device (VID:PID, name, serial) and its port/device labels.",
        "inputSchema": {"type": "object", "properties": {
            "only_connected": {"type": "boolean", "default": False,
                               "description": "Only return ports with a device attached."}}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "port_power",
        "title": "Switch USB port power",
        "description": "Turn a USB port off, on, toggle it, or power-cycle it (off, wait, on) to "
                       "reset the attached device. Address it by label or by location+port.",
        "inputSchema": {"type": "object", "properties": {
            **_TARGET_PROPS,
            "action": {"type": "string", "enum": sorted(VALID_ACTIONS)},
            "delay": {"type": "integer", "minimum": 1, "maximum": 60, "default": 2,
                      "description": "Seconds off during 'cycle'."},
            "force": {"type": "boolean", "default": False,
                      "description": "Required to switch a port that feeds a downstream hub."}},
            "required": ["action"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "set_label",
        "title": "Label a port or device",
        "description": "Set or clear a label. scope 'port' labels the physical slot "
                       "(location+port); scope 'device' labels the unit (device key VID:PID@serial "
                       "from list_ports) and follows it to any port. Empty label clears it.",
        "inputSchema": {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["port", "device"]},
            "location": _TARGET_PROPS["location"],
            "port": _TARGET_PROPS["port"],
            "key": {"type": "string", "description": "Device key, e.g. '0403:6001@AG0JNPD3'."},
            "label": {"type": "string", "maxLength": 80}},
            "required": ["scope", "label"]},
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
]


class ToolError(Exception):
    """Error reported back to the model as a tool result with isError=true."""


def _is_hub_device(dev):
    """True if the device on a port is itself a USB hub (e.g. 'VIA Labs ... USB2.0 Hub ... ppps')."""
    if not dev:
        return False
    text = f'{dev.get("description") or ""} {dev.get("serial") or ""}'.lower()
    return "hub" in text.split(",")[0] or "ppps" in text


def _flat_ports():
    """All ports as flat dicts, with labels and a 'feeds_hub' marker."""
    hubs, err = list_ports()
    if err:
        raise ToolError(err)
    labels = load_labels()
    rows = []
    for hub in hubs:
        for p in hub["ports"]:
            dev = p["device"]
            flags = p["flags"].lower()
            rows.append({
                "location": hub["location"],
                "port": p["port"],
                "port_label": labels["ports"].get(f'{hub["location"]}:{p["port"]}'),
                "powered": "power" in flags,
                "connected": "connect" in flags,
                "device": dev,
                "device_label": (labels["devices"].get(dev["key"]) or labels["devices"].get(dev["vidpid"]))
                                if dev else None,
                "feeds_hub": _is_hub_device(dev),
                "hub": hub["description"],
            })
    return rows


def _resolve_target(args):
    """Return the single port row addressed by label or location+port."""
    rows = _flat_ports()
    label = (args.get("label") or "").strip()
    if label:
        want = label.casefold()
        hits = [r for r in rows if (r["port_label"] or "").casefold() == want
                or (r["device_label"] or "").casefold() == want]
        if not hits:
            raise ToolError(f"no port or device labelled '{label}' on the connected hubs")
        if len(hits) > 1:
            where = ", ".join(f'{r["location"]}:{r["port"]}' for r in hits)
            raise ToolError(f"label '{label}' is ambiguous ({where}); use location+port")
        return hits[0]
    loc, port = args.get("location"), args.get("port")
    if loc is None or port is None:
        raise ToolError("give either 'label' or both 'location' and 'port'")
    for r in rows:
        if r["location"] == str(loc) and r["port"] == int(port):
            return r
    raise ToolError(f"port {loc}:{port} not found on the connected hubs")


def mcp_call_tool(name, args):
    """Run a tool; return a JSON-serialisable result. Raises ToolError."""
    if name == "list_ports":
        rows = _flat_ports()
        if args.get("only_connected"):
            rows = [r for r in rows if r["connected"]]
        return {"ports": rows}
    if name == "port_power":
        action = args.get("action")
        if action not in VALID_ACTIONS:
            raise ToolError(f"action must be one of {sorted(VALID_ACTIONS)}")
        row = _resolve_target(args)
        if row["feeds_hub"] and not args.get("force"):
            raise ToolError(f'{row["location"]}:{row["port"]} feeds a downstream hub; switching it '
                            "cuts power to every port behind it. Pass force=true only if the user "
                            "explicitly wants that.")
        delay = args.get("delay", 2) if action == "cycle" else None
        out, err = do_action(row["location"], row["port"], action, delay)
        if err:
            raise ToolError(err)
        return {"location": row["location"], "port": row["port"], "action": action,
                "port_label": row["port_label"], "device_label": row["device_label"],
                "device": row["device"], "uhubctl": out.strip()}
    if name == "set_label":
        scope = args.get("scope")
        if scope == "port":
            if args.get("location") is None or args.get("port") is None:
                raise ToolError("scope 'port' needs location and port")
            key = f'{args["location"]}:{args["port"]}'
        elif scope == "device":
            key = args.get("key") or ""
        else:
            raise ToolError("scope must be 'port' or 'device'")
        labels, err = set_label(scope, key, args.get("label", ""))
        if err:
            raise ToolError(err)
        return {"labels": labels}
    raise KeyError(name)


def mcp_handle(msg):
    """Handle one JSON-RPC message. Returns a response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if "id" not in msg:  # notification (e.g. notifications/initialized)
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def fail(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        asked = params.get("protocolVersion")
        version = asked if asked in MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSIONS[0]
        return ok({"protocolVersion": version,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": MCP_SERVER_INFO,
                   "instructions": MCP_INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return fail(-32602, "arguments must be an object")
        try:
            result = mcp_call_tool(name, args)
        except KeyError:
            return fail(-32602, f"unknown tool '{name}'")
        except (ToolError, ValueError, TypeError) as e:
            return ok({"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
        return ok({"content": [{"type": "text", "text": json.dumps(result, indent=1)}],
                   "structuredContent": result, "isError": False})
    return fail(-32601, f"method not found: {method}")


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "uhub_server/1.0"
    token = None  # set on the class before serving

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return _consttime_eq(header[7:].strip(), self.token)

    def _handle_mcp(self):
        """POST /mcp: JSON-RPC over MCP Streamable HTTP (JSON responses only)."""
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            msg = json.loads(self.rfile.read(length) or b"null")
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "parse error"}})
            return
        if isinstance(msg, list):
            replies = [r for r in (mcp_handle(m) for m in msg) if r is not None]
        else:
            replies = mcp_handle(msg)
        if not replies:  # only notifications / responses
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(200, replies)

    def do_DELETE(self):
        if self.path == "/mcp":  # stateless server: no sessions to end
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(404, {"error": "not found"})

    def do_GET(self):
        if self.path == "/mcp":  # no server-initiated SSE stream
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        if self.path == "/" or self.path == "/index.html":
            body = GUI_HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path == "/ports":
            hubs, err = list_ports()
            if err:
                self._send(500, {"error": err})
            else:
                self._send(200, {"hubs": hubs, "labels": load_labels()})
            return
        if self.path == "/labels":
            self._send(200, {"labels": load_labels()})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/mcp":
            self._handle_mcp()
            return
        if not self._authed():
            self._send(401, {"error": "unauthorized"})
            return
        if self.path not in ("/ports/action", "/labels"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid JSON body"})
            return

        if self.path == "/labels":
            scope = data.get("scope")
            label = data.get("label", "")
            if scope == "port":
                location = data.get("location")
                port = data.get("port")
                if location is None or port is None:
                    self._send(400, {"error": "location and port are required"})
                    return
                key = f"{location}:{port}"
            elif scope == "device":
                key = data.get("key")
                if not key:
                    self._send(400, {"error": "device key is required"})
                    return
            else:
                self._send(400, {"error": "scope must be 'port' or 'device'"})
                return
            labels, err = set_label(scope, key, label)
            if err:
                self._send(400, {"error": err})
            else:
                self._send(200, {"labels": labels})
            return

        location = data.get("location")
        port = data.get("port")
        action = data.get("action")
        delay = data.get("delay")
        if not all([location, port, action]):
            self._send(400, {"error": "location, port and action are required"})
            return
        out, err = do_action(location, port, action, delay)
        if err:
            self._send(400, {"error": err})
        else:
            self._send(200, {"result": out.strip()})


def _consttime_eq(a, b):
    if a is None or b is None:
        return False
    a, b = a.encode(), b.encode()
    if len(a) != len(b):
        return False
    result = 0
    for x, y in zip(a, b):
        result |= x ^ y
    return result == 0


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="uhubctl HTTPS control server")
    ap.add_argument("--host", default="0.0.0.0", help="bind address [0.0.0.0]")
    ap.add_argument("--port", type=int, default=8443, help="bind port [8443]")
    ap.add_argument("--token", default=os.environ.get("UHUB_TOKEN"),
                    help="shared bearer token (or set UHUB_TOKEN env var)")
    ap.add_argument("--cert", required=True, help="path to TLS cert (PEM)")
    ap.add_argument("--key", required=True, help="path to TLS private key (PEM)")
    args = ap.parse_args()

    if not args.token:
        sys.exit("error: no token provided (use --token or UHUB_TOKEN)")
    if len(args.token) < 16:
        sys.exit("error: token too short; use at least 16 characters")

    Handler.token = args.token

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=args.cert, keyfile=args.key)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"uhub_server listening on https://{args.host}:{args.port}", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", file=sys.stderr)
        httpd.shutdown()


if __name__ == "__main__":
    main()
