# olx-cli
Read public OLX.ro real-estate listings and keep local price snapshots (SQLite) to diff.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Test | `uv sync --locked --python 3.12 && uv run --locked pytest` |
| Test one | `uv run --locked pytest tests/test_cli.py -k <name>` |
| README command table | `uv run --locked python scripts/command-inventory.py` (`--check` is what CI runs) |
| Build | `uv build` |

## Runtime
- `uv`, Python >=3.10; dependency `Protego` (robots.txt).

## Gotchas
- Tests run with sockets disabled (`--disable-socket`) on synthetic responses.
- `OLX_MAX_AGE` comes from the environment or `${XDG_CONFIG_HOME:-~/.config}/olx-cli/config`; `OLX_MIN_INTERVAL` is environment only. Cache, state and history use the other XDG dirs under `olx-cli/`.
- Anonymous GETs only, robots.txt obeyed; exit 5 means blocked, stop and honor the cooldown.
- `--live` (doctor, drift, selftest) hits the real site: manual only.
