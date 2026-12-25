# olx-cli
Read public OLX.ro real-estate listings and keep local price snapshots (SQLite) to diff; plus own-account chat and ad commands.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Test | `uv sync --locked --python 3.12 && uv run --locked pytest` |
| Test one | `uv run --locked pytest tests/test_cli.py -k <name>` |
| README command table | `uv run --locked python scripts/command-inventory.py` (`--check` is what CI runs) |
| Build | `uv build` |

## Runtime
- `uv`, Python >=3.11; dependencies `Protego` (robots.txt) and `cli-session` (only its installed-copy check: live requests are refused outside a mise install); the account session is read from the user's Chrome profile Local Storage log on disk (`OLX_CHROME_PROFILE`), never over a debugging port. Account commands need `curl` with HTTP/2.

## Gotchas
- Tests are offline on synthetic responses.
- `OLX_MAX_AGE` and `OLX_CHROME_PROFILE` come from the environment or `${XDG_CONFIG_HOME:-~/.config}/olx-cli/config`; `OLX_MIN_INTERVAL` is environment only. Cache, state and history use the other XDG dirs under `olx-cli/`.
- Public reads are anonymous GETs with robots.txt obeyed; exit 5 means blocked, stop and honor the cooldown.
- `src/olx_cli/account.py` is the only authenticated code: bearer from `auth-login` (`${XDG_DATA_HOME}/olx-cli/auth.json`, 0600, about 20 min; it renews over plain HTTP and saves the rotated token; password login needs a browser, so the CLI has none), requests through `curl -K -` over HTTP/2, same `http.json` clock and cooldown as the anonymous client. `--profile`/`OLX_PROFILE`: named account (`auth-NAME.json`). Writes (`reply`, `edit-ad`) preview unless `--confirm`; never send one to test, read the preview. Tests fake `account.subprocess.run`.
- `--live` (doctor, drift, selftest) hits the real site: by hand or a scheduled health probe only.
