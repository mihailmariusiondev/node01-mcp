# MCP server

Typed MCP tools for local skill discovery and approved host operations. The
server runs on Linux and uses Streamable HTTP over loopback.

- `src/node01_mcp/server.py` registers tools and enforces request authorization.
- `src/node01_mcp/runtime.py` reads configuration and supervises subprocesses.
- `src/node01_mcp/skills.py` discovers and ranks operator-provided skills.
- Run `uv sync --locked` and `uv run --locked pytest` for offline tests.
- Regenerate help with `uv run --locked python scripts/command-inventory.py --write`.
- Never commit personal data. Keep configuration in `${XDG_CONFIG_HOME:-~/.config}/node01-mcp`.
- Use isolated temporary homes, configurations and loopback ports for tests. Keep approval and authorization checks at their existing boundaries.
