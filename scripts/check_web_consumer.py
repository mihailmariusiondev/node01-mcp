"""Read-only client check for a temporary loopback MCP server."""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from node01_mcp.server import WEB_HEADER


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)
    print(f"PASS {message}")


def mcporter(*args: str) -> dict:
    result = subprocess.run(
        ["mcporter", *args], capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"mcporter failed (exit {result.returncode})")
    return json.loads(result.stdout)


def unauthenticated_proxy_status(url: str) -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    request = Request(url, data=body, headers={
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        WEB_HEADER: "192.0.2.1",
    })
    try:
        with urlopen(request, timeout=10) as response:  # nosemgrep: dynamic-urllib-use-detected -- main() only accepts a loopback http URL
            return response.status
    except HTTPError as error:
        return error.code


async def check_clients(url: str, skill_name: str) -> None:
    check(unauthenticated_proxy_status(url) == 403, "proxy request rejected without authentication")
    async with Client(StreamableHttpTransport(url)) as client:
        names = {tool.name for tool in await client.list_tools()}
        check("load_skill" in names and "load_instructions" not in names, "FastMCP local tool listing")
        skill = await client.call_tool("load_skill", {"name": skill_name})
        data = skill.structured_content or {}
        check(not skill.is_error and data.get("name") == skill_name and bool(data.get("content")),
              "FastMCP local skill read")

    flags = ("--allow-http", "--no-oauth")
    local = await asyncio.to_thread(mcporter, "list", url, *flags, "--json")
    names = {tool["name"] for tool in local["tools"]}
    check("load_skill" in names and "load_instructions" not in names, "mcporter local tool listing")
    result = await asyncio.to_thread(
        mcporter, "call", f"{url}.load_skill", f"name={skill_name}", *flags, "--output", "json",
    )
    check(result.get("name") == skill_name and bool(result.get("content")), "mcporter local skill read")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="URL of the temporary loopback MCP instance")
    parser.add_argument("skill", help="Name of a synthetic skill")
    args = parser.parse_args()
    url = urlsplit(args.url)
    if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port:
        parser.error("provide a loopback HTTP URL with an explicit port")
    asyncio.run(check_clients(args.url, args.skill))


if __name__ == "__main__":
    main()
