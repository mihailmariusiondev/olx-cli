#!/usr/bin/env python3
"""Update the README command block from the installed CLI help."""
import argparse
import os
from pathlib import Path
import re
import subprocess
from textwrap import fill

README = Path(__file__).resolve().parents[1] / "README.md"
START = "<!-- cli-help:start -->"
END = "<!-- cli-help:end -->"


def help_for(*command):
    return subprocess.run(
        ["olx", *command, "--help"], check=True, capture_output=True, text=True,
        env={**os.environ, "COLUMNS": "100", "NO_COLOR": "1"},
    ).stdout


def usage_block(usage):
    body = fill(" ".join(usage.split()), width=94, subsequent_indent="       ",
                break_long_words=False, break_on_hyphens=False)
    return "```text\n" + body + "\n```"


def inventory():
    root = help_for().split("\n\n", 1)[0]
    commands = re.search(r"\{([a-z0-9,-]+)\}\s+\.\.\.", root)[1].split(",")
    sections = [usage_block(root)]
    for command in commands:
        usage, description, _ = help_for(command).split("\n\n", 2)
        sections.append(f"**`{command}`** — {' '.join(description.split())}\n\n" + usage_block(usage))
    return "\n\n".join(sections)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the README is out of date.")
    args = parser.parse_args()
    current = README.read_text(encoding="utf-8")
    before, body = current.split(START)
    _, after = body.split(END)
    generated = before + START + "\n\n" + inventory() + "\n\n" + END + after
    if args.check:
        if current != generated:
            parser.exit(1, "README CLI help is stale. Run scripts/command-inventory.py.\n")
    else:
        README.write_text(generated, encoding="utf-8")


if __name__ == "__main__":
    main()
