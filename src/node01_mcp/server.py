"""MCP server: shell, Telegram, WhatsApp and skill tools."""

from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
import json
import logging
import os
from pathlib import Path
import re
import shlex
import socket
import sys
import time
from typing import TYPE_CHECKING, Annotated, Any, cast

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.lifespan import lifespan
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers import Provider
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.versions import VersionSpec
import jsonref  # type: ignore[import-untyped]
from jsonschema import validate
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.middleware import Middleware as ASGIMiddleware
from starlette.responses import Response

from node01_mcp import skills
from node01_mcp.runtime import capture, config, default_config_path, environment, xdg_dir

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence


RAW = "raw"
DEFS = "$defs"
NULL_TYPE = {"type": "null"}
ARGUMENT = "argument"
PER_CHAT = "per_chat"
LIMIT_CHATS = "limit_chats"
CHAT_LIST = "chat.list"
MESSAGE_SEND = "message.send"
CHAT_CATCHUP = "chat.catchup"
WACLI = "wacli"
SYNC = "sync"
RUN = "run"
SEPARATOR = "--"
LOGGER = logging.getLogger(__name__)
# Child of uvicorn's logger: the only one with a handler (journal) and INFO level in this service.
CALL_LOGGER = logging.getLogger("uvicorn.error.node01")
GUARD_ENV = "NODE01_GUARD_HOOK"
GUARD_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable  # system Python first, as hooks expect
HOOK_TIMEOUT = 120
SPILL_DIR = xdg_dir("XDG_STATE_HOME", ".local/state") / "out"
SECRET_ASSIGNMENT = re.compile(r"""(\w*(?:KEY|TOKEN|SECRET|PASS\w*)\w*)=(?:"(?:\\.|[^"\\])*"?|'[^']*'?|\\.|\S)+""", re.IGNORECASE | re.DOTALL)
WEB_HEADER = "cf-connecting-ip"
ACCESS_AUD = "NODE01_ACCESS_AUD"
VERIFIED_WEB = ContextVar("verified_web", default=False)
WEB_ONLY_TOOLS = frozenset({"load_instructions"})
FRONTMATTER = re.compile(r"\A---\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
LOAD_INSTRUCTIONS_DESCRIPTION = "Read the operator's configured instructions."


def rules_body(text: str) -> str:
    """The rules file without its YAML frontmatter."""
    return FRONTMATTER.sub("", text, count=1).strip()


def instruction_tools(cfg: dict[str, Any]) -> list[Tool]:
    async def load_instructions() -> str:
        path = Path(cfg["server"].get("rules_file", default_config_path().with_name("instructions.md"))).expanduser()
        try:
            return rules_body(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            msg = f"Rules file unreadable ({type(exc).__name__})"
            raise ToolError(msg) from exc

    return [
        Tool.from_function(
            load_instructions,
            description=LOAD_INSTRUCTIONS_DESCRIPTION,
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        )
    ]


class WebOnly(Transform):
    """Hide WEB_ONLY_TOOLS from listing and calls unless the request came through the web path."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        if VERIFIED_WEB.get():
            return tools
        return [tool for tool in tools if tool.name not in WEB_ONLY_TOOLS]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        if name in WEB_ONLY_TOOLS and not VERIFIED_WEB.get():
            return None
        return await call_next(name, version=version)


# Fast, read-only lookups never wait behind long shell or CLI calls; shell takes its own slot
# (ExecutionLimit.slot) after its guard hook, so a slow hook never holds one.
UNLIMITED_TOOLS = frozenset({"search_skills", "load_skill", "list_skills", "search_tools", "shell"})


def exit_code(result: ToolResult) -> object:
    content = result.structured_content or {}
    return (result.meta or {}).get("exit_code", content.get("exit_code", 0))


class CallLog(Middleware):
    """One journal line per tool call; the shell command is cut and its secret-looking values hidden."""

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ToolResult]
    ) -> ToolResult:
        start, code, error = time.monotonic(), "-", "-"
        arguments = context.message.arguments or {}
        command = SECRET_ASSIGNMENT.sub(r"\1=***", str(arguments.get("command", "")))[:120]
        try:
            result = await call_next(context)
            code = str(exit_code(result))
            return result
        except BaseException as exc:
            error = type(exc.__cause__ or exc).__name__
            raise
        finally:
            CALL_LOGGER.info(
                "call tool=%s web=%s ms=%d exit=%s err=%s cmd=%r",
                context.message.name, get_http_headers().get(WEB_HEADER, "-"),
                (time.monotonic() - start) * 1000, code, error, command,
            )


class ExecutionLimit(Middleware):
    """One slot per request chain, including nested search dispatches."""

    def __init__(self, ceiling: int = 6) -> None:
        if ceiling < 1:
            msg = "max_concurrent_calls must be positive"
            raise ValueError(msg)
        self.semaphore = asyncio.Semaphore(ceiling)
        self.active: ContextVar[bool] = ContextVar("node01_execution_slot", default=False)

    async def on_call_tool(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, ToolResult]
    ) -> ToolResult:
        if context.message.name in UNLIMITED_TOOLS:
            return await call_next(context)
        async with self.slot():
            return await call_next(context)

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        if self.active.get():
            yield
            return
        async with self.semaphore:
            token = self.active.set(True)
            try:
                yield
            finally:
                self.active.reset(token)


def tool_name(op_id: str) -> str:
    return "tlgr_" + op_id.replace(".", "_").replace("-", "_")


def cli_schema(node: object) -> object:
    """PeerRef and similar raw-address models become their native CLI strings."""
    if isinstance(node, list):
        return [cli_schema(value) for value in node]
    if not isinstance(node, dict):
        return node
    if {RAW, "kind", "value"} <= node.get("properties", {}).keys():
        return {"type": "string", "description": "CLI address: @username, id, me or link"}
    out = {key: cli_schema(value) for key, value in node.items() if key != DEFS}
    # Optional params arrive as `X | None` with default null/false: advertise them as plain X
    # (run() drops null arguments, and omitted booleans are false anyway).
    options = out.get("anyOf")
    if isinstance(options, list) and len(options) == 2 and NULL_TYPE in options:
        inner = next(option for option in options if option != NULL_TYPE)
        out = {**inner, **{key: value for key, value in out.items() if key != "anyOf"}}
    if "default" in out and (out["default"] is None or out["default"] is False):
        del out["default"]
    return out


def parameters(schema: dict[str, Any]) -> dict[str, Any]:
    # Copy only the reachable request graph; the lazy registry is resolved once.
    return cast("dict[str, Any]", cli_schema(schema))


def cli_value(value: object) -> str:
    if isinstance(value, dict):
        return str(value[RAW]) if RAW in value else json.dumps(value)
    return str(value)


def option_args(param: dict[str, Any], value: object) -> list[str]:
    flag = next(flag for flag in param["flags"] if flag.startswith("--"))
    positive, _, negative = flag.partition("/")
    if isinstance(value, bool):
        if value:
            return [positive]
        if param.get("default") is False:
            return []
        return [negative or "--no-" + param["name"].replace("_", "-")]
    values = value if isinstance(value, list) else [value]
    return [positive + "=" + cli_value(item) for item in values]


def argv(op: dict[str, Any], arguments: dict[str, Any], cli: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    positional: list[str] = []
    for param in sorted(op["params"], key=lambda p: p.get("position", -1)):
        if param.get("secret"):
            continue
        value = arguments.get(param["name"], param.get("default"))
        if value is None:
            continue
        if param["type"] == ARGUMENT:
            positional.extend(cli_value(v) for v in (value if isinstance(value, list) else [value]))
        elif param["name"] in arguments:
            flags.extend(option_args(param, value))
    return [
        str(Path(cli["binary"]).expanduser()),
        "--json",
        "--no-input",
        "--enable-commands",
        op["id"],
        *(["--force"] if arguments.get("_force") else []),
        *(["--select", arguments["_select"]] if arguments.get("_select") else []),
        *op["path"].split(),
        *flags,
        "--",
        *positional,
    ]


async def guard(command: str, cwd: Path, ask: str = "") -> str:
    """Run the harness PreToolUse hook on a shell command line; returns the command to execute.
    `ask` adds a reason for the operator's OK that the command text alone does not show."""
    # Asks: the hook decides; with live_approval (web requests) it can ask the operator, local callers get a deny.
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd),
        "browser_transport": "node01-mcp",
        "live_approval": VERIFIED_WEB.get(),
        "ask": ask,
        "client": get_http_headers().get("x-forwarded-user-agent") or get_http_headers().get("user-agent", ""),
    }
    hook = await asyncio.create_subprocess_exec(
        GUARD_PYTHON, "-I", os.environ.get(GUARD_ENV) or str(default_config_path().with_name("guard.py")), "pre", "--codex",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(hook.communicate(json.dumps(payload).encode()), HOOK_TIMEOUT)
    except TimeoutError as exc:
        msg = f"⚠️ guard hook timed out after {HOOK_TIMEOUT} s and was killed; nothing ran"
        raise ToolError(msg) from exc
    finally:
        if hook.returncode is None:
            hook.kill()
            await hook.wait()
    if hook.returncode != 0:
        raise ToolError("⚠️ hook guard is broken, nothing was checked")
    try:
        decision = (json.loads(out) if out.strip() else {}).get("hookSpecificOutput") or {}
        if decision.get("permissionDecision") == "deny":
            raise ToolError(decision.get("permissionDecisionReason", "denied by the guard"))
        return (decision.get("updatedInput") or {}).get("command") or command
    except (ValueError, AttributeError):  # an unreadable answer is not an allow
        raise ToolError("⚠️ hook guard answered something unreadable, nothing ran") from None


class TelegramTool(Tool):
    operation: dict[str, Any] = Field(exclude=True)
    cli: dict[str, Any] = Field(exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if any(p.get("secret") and p["name"] in arguments for p in self.operation["params"]):
            msg = "Secret Telegram parameters must come from configured environment variables"
            raise ToolError(msg)
        arguments = {key: value for key, value in arguments.items() if value is not None}
        validate(arguments, self.parameters)
        env_names = list(self.cli.get("env_names", []))
        env_names.extend(
            p["envvar"] for p in self.operation["params"] if p.get("secret") and p.get("envvar")
        )
        for param in self.operation["params"]:
            if param["name"] in {"limit", "max"}:
                arguments.setdefault(param["name"], 10)
            elif param["name"] == LIMIT_CHATS:
                arguments.setdefault("limit_chats", 5)
            elif param["name"] == PER_CHAT:
                arguments.setdefault("per_chat", 2)
        command = argv(self.operation, arguments, self.cli)
        op_id = self.operation["id"]
        # Destructive operations and story operations need explicit approval;
        # sends are caught off the equivalent command line, as in the shell.
        ask = f"Telegram {op_id}" if self.operation.get("destructive") or op_id.startswith("story.") else ""
        if await guard(shlex.join(command), Path.home(), ask) != shlex.join(command):
            raise ToolError("the guard rewrote this call; a typed tool cannot run a rewritten command")
        result = await capture(command, {**self.cli, "env_names": env_names})
        return ToolResult(
            structured_content=compact_result(result), is_error=result["exit_code"] != 0
        )


class SearchAnnotations(Transform):
    """BM25SearchTransform builds search_tools/call_tool without annotations; call_tool reaches every write."""

    HINTS = {
        "search_tools": ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
        "call_tool": ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
    }

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [
            tool.model_copy(update={"annotations": self.HINTS[tool.name]}) if tool.name in self.HINTS else tool
            for tool in tools
        ]


class TelegramProvider(Provider):
    def __init__(self, schema: dict[str, Any], cfg: dict[str, Any]) -> None:
        super().__init__()
        resolved = jsonref.replace_refs(
            {
                "ops": {key: op["request_schema"] for key, op in schema["ops"].items()},
                DEFS: schema[DEFS],
            },
            merge_props=True,
        )
        self.tools = [
            TelegramTool(
                name=tool_name(op["id"]),
                description=operation_description(op),
                parameters=request_parameters(resolved["ops"][op["id"]], op),
                # A Telegram write reaches other people and cannot be unsent.
                annotations=ToolAnnotations(
                    read_only_hint=not op.get("mutating", False),
                    destructive_hint=bool(op.get("mutating", False)),
                    open_world_hint=bool(op.get("mutating", False)),
                ),
                operation=op,
                cli=cfg["cli"]["tlgr"],
            )
            for op in schema["ops"].values()
        ]
        assert len({tool.name for tool in self.tools}) == len(self.tools), "Tool name collision"
        visible = [tool_name(op_id) for op_id in cfg["telegram"]["visible_ops"]]
        assert set(visible) <= {tool.name for tool in self.tools}, (
            "Visible operation absent from schema"
        )
        self.add_transform(BM25SearchTransform(always_visible=visible))
        self.add_transform(SearchAnnotations())

    async def _list_tools(self) -> Sequence[Tool]:
        return self.tools


def compact_result(result: dict[str, Any]) -> dict[str, Any]:
    output = result["output"]
    if isinstance(output, str):
        with contextlib.suppress(json.JSONDecodeError):
            output = json.loads(output)
    content = dict(output) if isinstance(output, dict) else {"result": output}
    if result["stderr"]:
        content["stderr"] = result["stderr"]
    if result["exit_code"]:
        content["exit_code"] = result["exit_code"]
    if result["truncated"]:
        content["truncated"] = True
        content["hint"] = (
            "Output capped; narrow the query, use smaller limits or select fewer fields."
        )
    return content


def operation_description(op: dict[str, Any]) -> str:
    description = str(op["summary"]) + "\n" + str(op.get("description", ""))
    if op["id"] == CHAT_LIST:
        description += "\nNo limit parameter; narrow with search, folder, type or unread."
    elif op["id"] == MESSAGE_SEND:
        description += (
            "\nTo reply, set reply_to to the message ID (there is no message.reply operation)."
        )
    elif op["id"] == CHAT_CATCHUP:
        description += "\nDefaults: limit_chats=5, per_chat=2; override to request more."
    return description


SEARCH_SKILLS_DESCRIPTION = """Find the skill (step-by-step workflow) for a request.
Returns `recommended` (semantic): `top` = up to 3 picks with category and score, `separation` =
top / second score (near 1 = ambiguous), `needs_skill` (a hint); an empty top or `no_skill` means
no skill fits; `order_disagrees` means the picks are uncertain. A confident top pick also comes
back under `loaded` (its SKILL.md and file list). `text_matches` is an independent keyword ranking."""

LIST_SKILLS_DESCRIPTION = """Browse the skill catalogue by category, as plain text.
No category: one line per category with its skill names. A category name: its skills as
`name: description`."""

LOAD_SKILL_DESCRIPTION = """A skill's SKILL.md and the list of its files, by exact name.
file: a path from that list, e.g. references/x.md. A file over 100 KB is cut there."""


def skill_tools(cfg: dict[str, Any]) -> list[Tool]:
    async def search_skills(
        query: Annotated[
            str, Field(description="The request as one English sentence with its key nouns.")
        ],
    ) -> dict[str, Any]:
        return await skills.search(query, cfg)

    async def load_skill(name: str, file: str = skills.SKILL_FILE) -> dict[str, Any]:
        return await asyncio.to_thread(skills.load, name, file, cfg)

    async def list_skills(
        category: Annotated[
            str, Field(description="A category name, or empty for the category index.")
        ] = "",
    ) -> str:
        # `all` is a terminal option (~48k tokens): the tool serves the index instead.
        return await skills.list_skills(
            "" if category.strip().casefold() == "all" else category, cfg
        )

    return [
        Tool.from_function(
            search_skills,
            description=SEARCH_SKILLS_DESCRIPTION,
            annotations=ToolAnnotations(
                read_only_hint=True, destructive_hint=False, open_world_hint=True
            ),
        ),
        Tool.from_function(
            load_skill,
            description=LOAD_SKILL_DESCRIPTION,
            annotations=ToolAnnotations(
                read_only_hint=True, destructive_hint=False, open_world_hint=False
            ),
        ),
        Tool.from_function(
            list_skills,
            description=LIST_SKILLS_DESCRIPTION,
            # open world: a stale category cache makes it start a TypeSafe refile in the background
            annotations=ToolAnnotations(
                read_only_hint=True, destructive_hint=False, open_world_hint=True
            ),
        ),
    ]


def request_parameters(schema: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    result = parameters(schema)
    secrets = {p["name"] for p in op["params"] if p.get("secret")}
    result["properties"] = {
        k: v for k, v in result.get("properties", {}).items() if k not in secrets
    }
    result["properties"].update(
        {
            "_force": {"type": "boolean", "description": "Skip CLI confirmations."},
            "_select": {"type": "string", "description": "Comma-separated output fields."},
        }
    )
    result["required"] = [k for k in result.get("required", []) if k not in secrets]
    result["additionalProperties"] = False
    return result


def wacli_command(args: list[str]) -> str | None:
    """Find the root command, ignoring values of Cobra's persistent flags."""
    value_flags = {"--account", "--store", "--lock-wait", "--timeout"}
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in value_flags:
            skip = True
        elif arg == SEPARATOR:
            continue
        elif not arg.startswith("-"):
            return arg
    return None


class RunTool(Tool):
    cli: dict[str, Any] = Field(exclude=True)
    binary_name: str = Field(exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        validate(arguments, self.parameters)
        args = arguments["args"]
        if self.binary_name == WACLI and wacli_command(args) == SYNC:
            msg = "wacli sync must run as its own long-lived service, not through this tool"
            raise ToolError(msg)
        command = [self.cli["binary"], *args]
        if await guard(shlex.join(command), Path.home()) != shlex.join(command):
            raise ToolError("the guard rewrote this call; a typed tool cannot run a rewritten command")
        result = await capture(command, self.cli, arguments.get("stdin"))
        return ToolResult(
            structured_content=compact_result(result), is_error=result["exit_code"] != 0
        )


def shell_text(result: dict[str, Any]) -> str:
    """Plain text: stdout, stderr, and a footer when something needs flagging."""
    parts = [result["output"]]
    if result["stderr"]:
        parts.append("--- stderr ---\n" + result["stderr"])
    if result["exit_code"] or result["truncated"]:
        footer = f"exit {result['exit_code']}; stdout {result['stdout_bytes']} B, stderr {result['stderr_bytes']} B"
        if result["truncated"]:
            footer += "; head and tail kept, full output: " + (", ".join(result["spilled"]) or "none")
        parts.append(f"--- {footer} ---")
    return "\n".join(parts)


class ShellTool(Tool):
    settings: dict[str, Any] = Field(exclude=True)
    limit: Any = Field(default=None, exclude=True)
    extra_env: dict[str, str] = Field(default_factory=dict, exclude=True)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        validate(arguments, self.parameters)
        timeout = min(
            arguments.get("timeout_seconds", self.settings["timeout_default"]),
            self.settings["timeout_max"],
            300,
        )
        cwd = await asyncio.to_thread(
            Path(arguments.get("cwd", self.settings["cwd_default"])).expanduser
        )
        command = await guard(arguments["command"], cwd)
        try:
            async with self.limit.slot() if self.limit else contextlib.nullcontext():
                result = await capture(
                    ["bash", "-c", command],
                    {
                        "timeout": timeout,
                        "max_output_bytes": self.settings["max_output_bytes"],
                        "env_names": ["PATH", "XDG_RUNTIME_DIR", *self.extra_env],
                        "env": {
                            "PATH": self.settings["path"],
                            **self.extra_env,
                            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                        },
                    },
                    cwd=str(cwd),
                    parse_json=False,
                    spill_dir=SPILL_DIR,
                )
        except TimeoutError as exc:
            msg = f"Command timed out after {timeout} s and was killed"
            raise ToolError(msg) from exc
        return ToolResult(
            content=shell_text(result),
            meta={"exit_code": result["exit_code"]},
            is_error=result["exit_code"] != 0,
        )


def shell_tool(
    settings: dict[str, Any], limit: ExecutionLimit | None = None, extra_env: dict[str, str] | None = None
) -> ShellTool:
    return ShellTool(
        name="shell",
        description=(
            "Run a non-interactive bash command subject to the configured approval guard. "
            "Timeout is capped at 300 seconds."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "default": settings["timeout_default"],
                },
                "cwd": {"type": "string", "default": settings["cwd_default"]},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
        limit=limit,
        extra_env=extra_env or {},
        settings={
            **settings,
            "path": ":".join(str(Path(part).expanduser()) for part in settings["path"].split(":")),
        },
    )


async def run_tool(name: str, cli: dict[str, Any]) -> RunTool | None:
    try:
        await capture([cli["binary"], "--help"], cli)  # skips the runner when the binary is missing
    except FileNotFoundError:
        LOGGER.warning("%s binary missing; skipping runner", name)
        return None
    except (OSError, TimeoutError) as exc:
        LOGGER.warning(
            "%s help probe failed (%s); registering minimal runner", name, type(exc).__name__
        )
    skill = cli.get("skill", name)
    description = (
        f"Run {name} CLI commands; skill {skill!r} documents them."
    )
    return RunTool(
        name=name + "_run",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "args": {"type": "array", "items": {"type": "string"}},
                "stdin": {"type": "string"},
            },
            "required": ["args"],
            "additionalProperties": False,
        },
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
        cli=cli,
        binary_name=name,
    )


def schema_cache(binary: str) -> Path | None:
    """Cache file tied to the installed tlgr version: its schema dump costs seconds of CPU."""
    venv = Path(binary).resolve().parent.parent
    marks = [p.stat().st_mtime_ns for p in venv.glob("lib/*/site-packages/tlgr_cli-*.dist-info")]
    if not marks:
        return None
    return xdg_dir("XDG_CACHE_HOME", ".cache") / f"tlgr-schema-{max(marks)}.json"


async def telegram_provider(cfg: dict[str, Any]) -> TelegramProvider:
    cli = cfg["cli"]["tlgr"]
    cache = await asyncio.to_thread(schema_cache, cli["binary"])
    if cache and cache.exists():
        with contextlib.suppress(ValueError):  # cut halfway by a crash: made again below
            return TelegramProvider(json.loads(cache.read_text()), cfg)
    result = await capture(
        [cli["binary"], "schema", "--json"],
        # once per tlgr version, at startup: a busy host needs far more than a call's timeout
        {**cli, "max_output_bytes": 10_000_000, "timeout": 180},
    )
    if result["exit_code"] != 0 or result["truncated"]:
        msg = "schema unavailable or truncated"
        raise ValueError(msg)
    provider = TelegramProvider(result["output"]["result"], cfg)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        for old in cache.parent.glob("tlgr-schema-*.json"):
            old.unlink()
        cache.write_text(json.dumps(result["output"]["result"]))
    return provider


@lifespan
async def jev_clients(_server: FastMCP[Any]) -> Any:
    """Entered once at start (also with stateless HTTP); closes the pooled TypeSafe clients."""
    try:
        yield {}
    finally:
        LOGGER.info("closed %d TypeSafe clients", await asyncio.to_thread(skills.close_clients))


async def build_server() -> FastMCP[Any]:
    cfg = await asyncio.to_thread(config)
    server: FastMCP[Any] = FastMCP("node01", lifespan=jev_clients)
    limit = ExecutionLimit(cfg["server"].get("max_concurrent_calls", 6))
    server.add_middleware(CallLog())
    server.add_middleware(limit)
    shell_env = {**cfg["cli"].get("tlgr", {}).get("env", {}), **cfg["shell"].get("env", {})}
    server.add_tool(shell_tool(cfg["shell"], limit, shell_env))
    try:
        provider = await telegram_provider(cfg)
    except (
        OSError,
        TimeoutError,
        ValueError,
        KeyError,
        TypeError,
        AssertionError,
        jsonref.JsonRefError,
    ) as exc:
        # Do not log raw schema/help output: a source may include private data.
        LOGGER.warning(
            "Telegram schema unavailable (%s); skipping Telegram tools", type(exc).__name__
        )
    else:
        server.add_provider(provider)
    for name, settings in cfg["cli"].items():
        if settings.get("mode") == RUN:
            runner = await run_tool(name, settings)
            if runner is not None:
                server.add_tool(runner)
    for tool in [*skill_tools(cfg), *instruction_tools(cfg)]:
        server.add_tool(tool)
    server.add_transform(WebOnly())
    return server


def peer_uid(scope: dict[str, Any]) -> int | None:
    """uid owning the client end of a loopback connection, read from /proc/net/tcp (IPv4 only,
    which is all the server binds); None when the socket is not found."""
    if not scope.get("client") or not scope.get("server"):
        return None
    ends = [socket.inet_aton(host)[::-1].hex().upper() + f":{port:04X}" for host, port in (scope["client"], scope["server"])]
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1:3] == ends:
            return int(fields[7])
    return None


class LocalPeer:
    """Only this user's processes and root (cloudflared runs as root) may reach the endpoint, and whatever
    came through the tunnel must carry a valid Cloudflare Access token for the origin app
    (https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/).
    So the web-only listing (WebOnly) varies by verified authorization, not by a bare header."""

    def __init__(self, app: Any, access: JWTVerifier | None, web_header: str = WEB_HEADER) -> None:
        self.app, self.access = app, access
        self.web_header = web_header.lower().encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if peer_uid(scope) not in {os.getuid(), 0}:
            await Response("Forbidden peer", status_code=403)(scope, receive, send)
            return
        headers = dict(scope["headers"])
        web = self.web_header in headers
        if web or WEB_HEADER.encode() in headers:
            token = headers.get(b"cf-access-jwt-assertion", b"").decode("ascii", errors="replace")
            if not self.access or not token or await self.access.verify_token(token) is None:
                await Response("Cloudflare Access token missing or invalid", status_code=403)(scope, receive, send)
                return
        context_token = VERIFIED_WEB.set(web)
        try:
            await self.app(scope, receive, send)
        finally:
            VERIFIED_WEB.reset(context_token)


def access_verifier(cfg: dict[str, Any]) -> JWTVerifier | None:
    """None when unconfigured: then every tunnel request is refused."""
    team = cfg.get("access_team_domain")
    aud = environment({"env_names": [ACCESS_AUD]}).get(ACCESS_AUD)
    if not team or not aud:
        LOGGER.warning("access_team_domain or %s unset: refusing all tunnel requests", ACCESS_AUD)
        return None
    return JWTVerifier(jwks_uri=f"https://{team}/cdn-cgi/access/certs", issuer=f"https://{team}", audience=aud)


async def main() -> None:
    cfg = (await asyncio.to_thread(config))["server"]
    server = await build_server()
    await server.run_async(
        transport="http", host=cfg["host"], port=cfg["port"], stateless_http=True, show_banner=False,
        host_origin_protection="auto",  # DNS-rebinding guard: Host must be loopback (cloudflared rewrites it), browser Origins rejected
        middleware=[ASGIMiddleware(LocalPeer, access=access_verifier(cfg), web_header=cfg.get("web_header", WEB_HEADER))],
        uvicorn_config={"proxy_headers": False},  # LocalPeer needs the real socket peer, not cloudflared's X-Forwarded-For
    )


def run() -> None:
    """Console entry: `node01-mcp`."""
    if sys.argv[1:] in (["-h"], ["--help"]):
        sys.stdout.write(
            "usage: node01-mcp\n"
            "Serves the MCP endpoint on the host and port of [server] in the config file\n"
            "(${XDG_CONFIG_HOME:-~/.config}/node01-mcp/config.toml, or MCP_CONFIG_PATH). See config.example.toml.\n"
        )
        return
    asyncio.run(main())


if __name__ == "__main__":
    run()
