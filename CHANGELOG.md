# Changelog

## Unreleased

- A command whose output cannot be saved is killed, quoted secrets with spaces stay out of the call log, and a damaged Telegram schema cache is made again.

- A guard hook that answers something unreadable is refused with a tool error; `search_skills` reports `gate_off` when the configured `router_skill` is not a filed skill.

- Publish a minimal local config example and reproducible help documentation.
- Use external configuration for operator instructions, guard, environment
  file, shell environment and optional skill router.
- Verify web authorization before exposing web-only instructions or enabling
  live approval, including when a custom web header is configured.
- Support standard help for the skills CLI.
- The guard hook runs under the system Python when present, else the server interpreter.
- Data, state and cache directories follow `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME` (same defaults as before).

## 0.1.0

- Serve local skill discovery and guarded host tools over Streamable HTTP.
