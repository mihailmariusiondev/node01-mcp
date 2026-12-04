"""Synchronize the README's command reference with the installed CLI help."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
START, END = "<!-- cli-help:start -->", "<!-- cli-help:end -->"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    args = parser.parse_args()
    path = ROOT / "README.md"
    original = path.read_text()
    before, _, remaining = original.partition(START)
    _, marker, after = remaining.partition(END)
    if not marker:
        raise SystemExit("README help markers are missing")
    helps = [subprocess.check_output([command, "--help"], text=True).rstrip()
             for command in ("node01-mcp", "node01-skills")]
    expected = before + START + "\n\n```text\n" + "\n\n".join(helps) + "\n```\n\n" + END + after
    if args.write:
        path.write_text(expected)
    elif original != expected:
        raise SystemExit("README help is out of date. Run scripts/command-inventory.py --write.")


if __name__ == "__main__":
    main()
