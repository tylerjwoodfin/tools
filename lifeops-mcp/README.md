# Life-ops MCP

Stdio [MCP](https://modelcontextprotocol.io/) server that wraps Tyler's personal life-ops CLIs for Claude, Codex, and other MCP clients.

## Tools

| Tool | Wraps |
|------|--------|
| `cabinet_get` / `cabinet_put` | `cabinet --get` / `--put` (sensitive keys redacted on get) |
| `remind_save` | `remind --save --when … --title …` |
| `foodlog_add` | `~/git/tools/foodlog/main.py <food> <calories>` |
| `milestone_add` | `~/git/tools/milestone/main.py <text>` |
| `immich_search` | Immich HTTP API (`/api/search/smart`) |

## Setup

```bash
cd ~/git/tools/lifeops-mcp
python3 -m venv --system-site-packages .venv   # foodlog and milestone use system packages (cabinet, …)
.venv/bin/pip install -r requirements.txt
```

### Immich (optional)

```bash
cabinet --put immich api_url https://immich.tyler.cloud   # your URL
cabinet --put immich api_key <api-key-from-immich-settings>
```

### Register with Claude and Codex

```bash
D=~/git/tools/lifeops-mcp
claude mcp add --scope user life-ops -e PATH="$PATH" -- $D/.venv/bin/python $D/server.py
codex mcp add life-ops --env PATH="$PATH" -- $D/.venv/bin/python $D/server.py
```

`PATH` is passed so the server can find `cabinet` and `remind` when an editor starts the agent. Start a new agent session afterwards.

## Skill

See `~/git/dotfiles/agent-skills/life-ops/` (symlinked into `~/.claude/skills/` and `~/.agents/skills/`).

## Smoke test

```bash
# List tools via MCP inspector if installed, or import-check:
.venv/bin/python -c "import server; print([t for t in dir(server) if not t.startswith('_')])"
```

Do not print to stdout from this server except via the MCP SDK — stdout is the transport.
