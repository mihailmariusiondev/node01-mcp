# node01-mcp
Typed FastMCP server (Streamable HTTP on loopback, Linux) exposing skill discovery, Telegram, WhatsApp and a vetted shell, plus the `node01-skills` CLI.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Install | `uv sync --locked --python 3.12` |
| Test | `uv run --locked pytest` |
| Test one | `uv run --locked pytest tests/test_offline.py -k NAME` |
| Command inventory | `uv run --locked python scripts/command-inventory.py --write` (CI runs it with `--check`) |

## Runtime
- Python 3.12+, uv. `scripts/check_web_consumer.py` also needs the `mcporter` CLI.

## Gotchas
- Layout: `src/node01_mcp/server.py` registers tools and authorizes requests, `runtime.py` loads config and supervises subprocesses, `skills.py` ranks skills (same folder).
- Config is TOML at `MCP_CONFIG_PATH`, else `$XDG_CONFIG_HOME/node01-mcp/config.toml` (template: `config.example.toml`). Secrets come from the dotenv file `NODE01_ENV_FILE`, else `.env` beside the config, and only the names a CLI lists in `env_names` are loaded.
- Every shell command passes a guard hook that can deny or ask for approval (`NODE01_GUARD_HOOK`, else `guard.py` beside the config). Keep approval and authorization checks where they are.
- Dependencies are exact pins on purpose: a bump is a reviewed change.
- Tests use temporary homes, configs and loopback ports; never point them at a real config. `scripts/check_web_consumer.py` targets a temporary loopback server: run it by hand only.
