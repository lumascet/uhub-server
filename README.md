# uhub_server

A small, dependency-free HTTPS control server that exposes
[`uhubctl`](https://github.com/mvp/uhubctl) over a token-authenticated REST API
and a web UI, so a remote machine (e.g. a VM) can list and power-cycle ports on
smart (per-port-power-switching / `ppps`) USB hubs.

Runs on the host that the USB hubs are physically attached to. Python 3.8+,
standard library only.

## Screenshots

<table>
  <tr>
    <td align="center"><img src="docs/screenshot-by-hub.png" alt="uhub_server web UI — by hub" height="520"></td>
    <td align="center"><img src="docs/screenshot-by-label.png" alt="uhub_server web UI — by label" height="520"></td>
  </tr>
  <tr>
    <td align="center"><em>By hub</em> — ports grouped per USB hub, with live power/link state</td>
    <td align="center"><em>By label</em> — your labeled ports, sorted by label</td>
  </tr>
</table>

## Features

- List all switchable ports on all `ppps` hubs (`GET /ports`)
- Power `off` / `on` / `cycle` / `toggle` a port (`POST /ports/action`)
- Persisted, human-friendly labels for ports and devices (`POST /labels`)
- MCP server at `/mcp` so AI agents (e.g. Claude Code) can list and power-cycle ports by label
- Built-in single-page web UI (served at `/`) with "by hub" and "by label" views
- Bearer-token auth on every endpoint except `GET /health`
- TLS (HTTPS) required

## Requirements

- `uhubctl` installed and on `PATH` on the host
- Python 3.8+
- A TLS certificate + key (self-signed is fine on a trusted LAN)

## Setup

1. **Generate a self-signed certificate** (valid for the host's IP/hostname):

   ```bash
   openssl req -x509 -newkey rsa:2048 -nodes \
     -keyout uhub-key.pem -out uhub-cert.pem \
     -days 3650 -subj "/CN=uhub" \
     -addext "subjectAltName=IP:10.0.11.5"
   ```

   > `uhub-cert.pem` / `uhub-key.pem` are git-ignored — never commit the key.

2. **Pick a strong token** (≥ 16 chars; the server refuses shorter ones):

   ```bash
   openssl rand -hex 32
   ```

3. **Run it:**

   ```bash
   UHUB_TOKEN=<your-token> python3 uhub_server.py \
     --cert uhub-cert.pem --key uhub-key.pem --port 8443
   ```

   Then open `https://<host-ip>:8443/` and enter the token.

## Run as a service

See [`uhub.service.example`](uhub.service.example) for a systemd unit. Copy it
to `/etc/systemd/system/uhub.service`, set the token, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now uhub
```

## Configuration

| Flag      | Env          | Default     | Notes                                   |
|-----------|--------------|-------------|-----------------------------------------|
| `--host`  |              | `0.0.0.0`   | Bind address                            |
| `--port`  |              | `8443`      | Bind port                               |
| `--token` | `UHUB_TOKEN` | *(required)*| Shared bearer token, ≥ 16 chars         |
| `--cert`  |              | *(required)*| Path to TLS cert (PEM)                  |
| `--key`   |              | *(required)*| Path to TLS private key (PEM)           |

Labels are stored in `uhub_labels.json` next to the script (override with the
`UHUB_LABELS` env var). The live file is git-ignored; see
[`uhub_labels.example.json`](uhub_labels.example.json) for the format.

## API

All endpoints except `GET /health` require an
`Authorization: Bearer <token>` header.

| Method | Path             | Description                                  |
|--------|------------------|----------------------------------------------|
| `GET`  | `/`              | Web UI                                        |
| `GET`  | `/health`        | Liveness check (no auth)                      |
| `GET`  | `/ports`         | List all switchable ports on all `ppps` hubs  |
| `POST` | `/ports/action`  | `{location, port, action}` — off/on/cycle/toggle |
| `POST` | `/labels`        | Set/clear a port or device label              |
| `POST` | `/mcp`           | MCP server (see below)                        |

Example:

```bash
curl -k -H "Authorization: Bearer $UHUB_TOKEN" https://10.0.11.5:8443/ports
```

## MCP server (for AI agents)

`POST /mcp` speaks the [Model Context Protocol](https://modelcontextprotocol.io)
(Streamable HTTP transport, stateless, JSON responses), protected by the same
bearer token. Still standard library only.

| Tool | What it does |
|------|--------------|
| `list_ports` | All switchable ports with power/link state, attached device and its port/device labels. `only_connected` filters to ports with a device. |
| `port_power` | `off` / `on` / `toggle` / `cycle` a port, addressed by `label` (slot label like `"3"` or device label like `"XILINX DEBUGGER"`) or by `location` + `port`. |
| `set_label` | Set or clear a port (slot) or device label. |

Safety rules built into `port_power`:

- A port that feeds a **downstream hub** is refused unless `force: true` is
  passed. Switching it would cut power to every port behind it.
- A label that matches more than one port (e.g. two identical debuggers) is
  refused with the candidate locations; the agent must then use
  `location` + `port`.

### Connect Claude Code

```bash
claude mcp add --transport http uhub https://usbhub.int.fantana.at/mcp \
  --header "Authorization: Bearer <token>"
```

Claude Code runs on Node.js, which doesn't trust the Windows/macOS certificate
store by default. If the URL uses a private CA (or the self-signed cert),
point Node at it before starting Claude Code:

```bash
export NODE_EXTRA_CA_CERTS=/path/to/fantana-lan-ca.crt
# PowerShell: $env:NODE_EXTRA_CA_CERTS = "C:\path\to\fantana-lan-ca.crt"
```

Then run `/mcp` inside Claude Code to check that `uhub` is connected.

## Security notes

- Always run behind TLS and restrict access at the network/firewall layer to
  trusted source networks.
- The bearer token grants full power-control over the hubs — treat it as a
  secret. Never commit it (not in code, not in the systemd unit).
- The server only invokes `uhubctl` with validated `location`/`port` arguments.
- Anyone (or any agent) holding the token can switch ports via `/mcp`. Agents
  should ask before switching a port that has a device on it.
