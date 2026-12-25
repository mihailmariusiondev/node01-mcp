"""CLI isolation and bounded execution."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
import signal
import time
import tomllib
from typing import Any, BinaryIO

from dotenv import dotenv_values

CONFIG_ENV = "MCP_CONFIG_PATH"
ENV_FILE = "NODE01_ENV_FILE"
KEEP_SPILLS = 50


def xdg_dir(variable: str, fallback: str) -> Path:
    """The tool's own directory under an XDG base (data, state or cache), env override first."""
    return Path(os.environ.get(variable) or Path.home() / fallback).expanduser() / "node01-mcp"


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "node01-mcp" / "config.toml"


def config() -> dict[str, Any]:
    cfg = tomllib.loads(Path(os.environ.get(CONFIG_ENV) or default_config_path()).read_text())
    for cli in cfg["cli"].values():
        cli["binary"] = str(Path(cli["binary"]).expanduser())
    cfg["server"]["skill_roots"] = [
        str(Path(root).expanduser()) for root in cfg["server"]["skill_roots"]
    ]
    return cfg


def environment(cli: dict[str, Any]) -> dict[str, str]:
    """Load only the configured names from the dotenv file."""
    names = cli.get("env_names", [])
    env_file = Path(os.environ.get(ENV_FILE) or default_config_path().with_name(".env")).expanduser()
    values = dotenv_values(env_file, interpolate=False) if names else {}
    env = {"HOME": str(Path.home()), "PATH": os.environ.get("PATH", os.defpath)}
    env.update({name: value for name in names if (value := values.get(name)) is not None})
    env.update({name: str(value) for name, value in cli.get("env", {}).items() if name in names})
    return env


def clip(head: bytes, tail: bytes, total: int) -> str:
    """Head and tail of a stream, with the omitted byte count between them."""
    gap = total - len(head) - len(tail)
    mark = f"\n[... {gap} bytes omitted ...]\n".encode() if gap else b""
    return (head + mark + tail).decode("utf-8", errors="replace")


def open_spill(directory: Path, name: str, spills: list[str]) -> BinaryIO:
    """Owner-only file for a full stream; only the newest KEEP_SPILLS files stay."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    old = sorted(directory.glob("*.std*"), key=lambda f: f.name)
    for stale in old[: max(0, len(old) - KEEP_SPILLS + 1)]:
        stale.unlink(missing_ok=True)
    path = directory / name
    spills.append(str(path))
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


async def capture(
    argv: list[str],
    cli: dict[str, Any],
    stdin: str | None = None,
    *,
    cwd: str | None = None,
    parse_json: bool = True,
    spill_dir: Path | None = None,
) -> dict[str, Any]:
    """Drain both pipes keeping one budget per stream (head+tail); kill the whole group."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        env=environment(cli),
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    half = int(cli["max_output_bytes"]) // 2
    stamp = f"{time.time_ns()}-{process.pid}"
    spills: list[str] = []

    async def drain(reader: asyncio.StreamReader | None, name: str) -> tuple[bytes, bytes, int]:
        """Keep the first and last `half` bytes; with a spill dir, the full stream goes to a file."""
        assert reader is not None
        head, tail, total = bytearray(), bytearray(), 0
        spill = None
        try:
            while chunk := await reader.read(8192):
                total += len(chunk)
                if spill:
                    spill.write(chunk)
                elif spill_dir and total > 2 * half:
                    spill = open_spill(spill_dir, f"{stamp}.{name}", spills)
                    spill.write(bytes(head) + bytes(tail) + chunk)
                room = max(0, half - len(head))
                head += chunk[:room]
                tail += chunk[room:]
                del tail[:-half]
        finally:
            if spill:
                spill.close()
        return bytes(head), bytes(tail), total

    async def feed() -> None:
        if process.stdin is not None:
            try:
                process.stdin.write((stdin or "").encode())
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

    try:
        async with asyncio.timeout(float(cli["timeout"])):
            stdout, stderr, _, _ = await asyncio.gather(
                drain(process.stdout, "stdout"), drain(process.stderr, "stderr"),
                process.wait(), feed(),
            )
    except BaseException:  # also a full disk while spilling: the child never outlives the call
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise
    text, err = clip(*stdout), clip(*stderr)
    result: dict[str, Any] = {
        "exit_code": process.returncode,
        "truncated": any(total > len(head) + len(tail) for head, tail, total in (stdout, stderr)),
        "stderr": err,
        "output": text,
        "stdout_bytes": stdout[2],
        "stderr_bytes": stderr[2],
        "spilled": spills,
    }
    if parse_json:
        with contextlib.suppress(json.JSONDecodeError):
            result["output"] = json.loads(text)
    return result
