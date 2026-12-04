"""Offline checks: no network and no host tools (tlgr, wacli, the guard hook). Run: uv run --group dev pytest"""
import asyncio
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

from node01_mcp import runtime, server, skills

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_loads(monkeypatch):
    monkeypatch.setenv(runtime.CONFIG_ENV, str(ROOT / "config.example.toml"))
    cfg = runtime.config()
    assert {"server", "shell", "telegram", "cli", "skills"} <= cfg.keys()
    assert cfg["cli"] == {}
    assert cfg["server"]["skill_roots"] == []
    assert cfg["skills"]["categories"]


def test_rules_body_strips_frontmatter():
    assert server.rules_body("---\nname: x\n---\n# Rules\n") == "# Rules"
    assert server.rules_body("# No frontmatter\n") == "# No frontmatter"


def test_logged_command_hides_secret_values():
    cleaned = server.SECRET_ASSIGNMENT.sub(r"\1=***", "API_KEY=abc123 curl TOKEN=t PLAIN=1")
    assert cleaned == "API_KEY=*** curl TOKEN=*** PLAIN=1"


def test_wacli_command_skips_flag_values():
    assert server.wacli_command(["--account", "x", "--lock-wait", "5", "sync"]) == "sync"
    assert server.wacli_command(["--", "chats", "list"]) == "chats"


def test_load_skill_serves_files_and_refuses_traversal(tmp_path):
    skill = tmp_path / "demo"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: Demo Skill\ndescription: A demo.\n---\nBody\n")
    (skill / "references" / "a.md").write_text("A")
    (tmp_path / "secret.txt").write_text("outside")
    cfg = {"server": {"skill_roots": [str(tmp_path)]}}
    loaded = skills.load("demo", cfg=cfg)
    assert loaded["files"] == ["references/a.md"] and "Body" in loaded["content"]
    assert skills.load("Demo Skill", cfg=cfg)["name"] == "demo"  # frontmatter name as alias
    assert "error" in skills.load("demo", "../secret.txt", cfg)


def test_guard_fails_closed_without_a_working_hook(monkeypatch, tmp_path):
    monkeypatch.setenv(server.GUARD_ENV, str(tmp_path / "missing-hook.py"))
    with pytest.raises(ToolError, match="guard is broken"):
        asyncio.run(server.guard("echo hi", tmp_path))


def test_server_builds_without_telegram_or_wacli(monkeypatch, tmp_path):
    (tmp_path / "config.toml").write_text(
        '[server]\nskill_roots = []\n[shell]\ntimeout_default = 5\ntimeout_max = 5\ncwd_default = "~"\n'
        'max_output_bytes = 1000\npath = "/usr/bin"\n[telegram]\nvisible_ops = []\n[cli]\n'
    )
    monkeypatch.setenv(runtime.CONFIG_ENV, str(tmp_path / "config.toml"))
    built = asyncio.run(server.build_server())
    names = {tool.name for tool in asyncio.run(built.list_tools())}
    assert {"shell", "search_skills", "load_skill", "list_skills"} <= names


def test_listing_works_on_a_fresh_home(monkeypatch, tmp_path):
    """The first listing starts a background refile that logs under ~/.local/state, which does not exist yet."""
    skill = tmp_path / "roots" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\ndescription: A demo.\n---\nBody\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv(runtime.CONFIG_ENV, str(ROOT / "config.example.toml"))
    monkeypatch.setattr(skills, "CATEGORY_CACHE", tmp_path / "share" / "categories.json")
    monkeypatch.setattr(skills, "CATEGORY_LOCK", tmp_path / "share" / "categories.lock")
    cfg = runtime.config()
    cfg["server"]["skill_roots"] = [str(tmp_path / "roots")]
    spawned = []
    def record_spawn(argv, **kwargs):
        spawned.append(argv)
    monkeypatch.setattr(skills.subprocess, "Popen", record_spawn)
    text = asyncio.run(skills.list_skills("", cfg))
    assert spawned[0][-2:] == ["node01_mcp.skills", "classify"]
    assert "unclassified: demo" in text
    assert (tmp_path / "home/.local/state/node01-mcp/classify.log").exists()


def test_environment_file_uses_config_directory_and_explicit_override(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv(runtime.ENV_FILE, raising=False)
    default = tmp_path / "node01-mcp" / ".env"
    default.parent.mkdir()
    default.write_text("DEMO_SETTING=default\nUNLISTED=ignored\n")
    cli = {"env_names": ["DEMO_SETTING"]}
    assert runtime.environment(cli)["DEMO_SETTING"] == "default"
    assert "UNLISTED" not in runtime.environment(cli)

    override = tmp_path / "alternate.env"
    override.write_text("DEMO_SETTING=override\n")
    monkeypatch.setenv(runtime.ENV_FILE, str(override))
    assert runtime.environment(cli)["DEMO_SETTING"] == "override"


def test_proxy_authorization_marks_only_verified_web_requests(monkeypatch):
    observed = []

    async def app(_scope, _receive, _send):
        observed.append(server.VERIFIED_WEB.get())

    class Authorized:
        async def verify_token(self, _token):
            return object()

    monkeypatch.setattr(server, "peer_uid", lambda _scope: server.os.getuid())
    local_peer = server.LocalPeer(app, Authorized(), "x-proxy-marker")

    async def request(headers):
        messages = []

        async def send(message):
            messages.append(message)

        await local_peer({"type": "http", "headers": headers}, None, send)
        return messages

    assert not asyncio.run(request([]))
    assert asyncio.run(request([(b"x-proxy-marker", b"test")]))[0]["status"] == 403
    assert not asyncio.run(request([
        (b"x-proxy-marker", b"test"),
        (b"cf-access-jwt-assertion", b"local-test-token"),
    ]))
    assert observed == [False, True]
    assert server.VERIFIED_WEB.get() is False


def test_skill_router_uses_configured_name(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(skills, "client", lambda _settings: object())

    def ask(_client, _deadline, _state, questions):
        assert "demo-router" in questions
        choice = SimpleNamespace(choice=skills.NO_SKILL, probabilities={skills.NO_SKILL: 1.0})
        return SimpleNamespace(
            choices={skills.CATEGORY: choice, skills.CATEGORY + skills.REVERSED: choice},
            nouls={skills.NEEDS: SimpleNamespace(noul=0.1), "demo-router": SimpleNamespace(noul=0.9)},
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(skills, "ask", ask)
    result, confident = skills.jev(
        "file a document",
        {"demo-router": {"description": "Documentation router"}},
        {"demo-router": ["docs"]},
        {"router_skill": "demo-router", "categories": {"docs": {"what": "Docs", "not_for": "Other"}}},
        0,
    )
    assert confident and result["top"][0]["name"] == "demo-router"


def test_skills_help_exits_normally(monkeypatch, capsys):
    monkeypatch.setattr(skills.sys, "argv", ["node01-skills", "--help"])
    skills.main()
    assert capsys.readouterr().out.startswith("usage: node01-skills")


def test_data_state_and_cache_directories_follow_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert runtime.xdg_dir("XDG_DATA_HOME", ".local/share") == tmp_path / "home/.local/share/node01-mcp"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert runtime.xdg_dir("XDG_DATA_HOME", ".local/share") == tmp_path / "data/node01-mcp"
