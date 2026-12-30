---
name: olx-cli
description: "OLX.ro via the olx CLI: search listings, read ads, price snapshots, my ads, chats, wallet, orders."
---

Use the installed `olx` command (`command -v olx`; a mise pin of this repo,
never run from a checkout). Run `olx --json doctor`. Public reads need no credentials. Read `olx --help` and command-specific help. Start with
a narrow public search (a town name several places share needs `--county`) and use the returned listing URL for detail. A run
stops after 20 requests (200 with `--all`, detail pages included) and returns
`next_cursor` with `truncated`: repeat with `--cursor` to continue;
`--dry-run` prints the estimate. `--details` only when the detail fields are needed. If OLX imposes a cooldown,
wait for it to expire. Run `olx selftest` for fixture-based diagnostics or
`olx selftest --live` to check the public site and local history commands. `snapshot` records observations locally in SQLite
and makes only GET requests to OLX. Use `diff` and `history` offline.

```sh
olx --json search --county Cluj --city Cluj-Napoca --deal rent --limit 5
olx --json search --county Cluj --deal rent --sort price-asc --posted-since 7d
olx detail "$OLX_LISTING_URL" --format jsonl
olx snapshot --county Cluj
```

Own account (chat inbox, own ads, edits): the CLI copies the session by itself from the user's Chrome profile files (`OLX_CHROME_PROFILE`; or `olx auth-login`) and
renews it over HTTP (and signs in again with Chrome's sign-in cookie when OLX ends the renewal token, about a day in); `auth-status` says
whether it does. Password login needs a browser, so never promise a
browserless first login. Exit 3 means log in again. `counters`, `chats`, `chat`,
`my-ads`, `my-ad` and `stats` (per-day views and conversations) read, and so do `profile`, `contact-details`, `wallet`, `packages`, `favorites`, `saved-searches`, `notifications`, `payments`, `invoices`, `orders --side purchases|sales`, `ratings --tab ...`, `notification-settings`, `kyc`, `tax-status` (lists take `--limit`, `--offset`; `docs/COVERAGE.md` maps every site page). `seller SLUG` reads a seller's public ad page. `reply`, `mark-read`, `edit-ad` and `ad-action` only print
the exact request until you add `--confirm`; show the preview to the user
before confirming. One request at a time; on exit 5 wait for the cooldown.

## Traps

- Pipes: `set -o pipefail` first, or the exit code you see is the pipe's, not the CLI's. Never `| head -c N` on JSON (it cuts the envelope mid-object): use `--json | jq '...'` or the limit flag (`--limit N`).
- Exit codes: 0 ok (empty or not found too), 1 local failure, 2 usage, 3 login needed, 4 upstream down or page shape changed, 5 blocked or robots.txt (stop, never loop), 6 write sent but not confirmed (`write_happened: "unknown"`: run the check in `next_step`, never resend first). Read `ok`, `outcome`, `exit_code` and the `next_step` hint of the JSON envelope, not the message text.
- Search flags match the sibling CLIs (storia, publi24, imobiliare): `olx --json search --county Cluj --deal rent --kind apartments --price-max 500 --limit 5`; `--transaction`, `--property`, `--estate`, `--category`, `--max-price`, `--amount`, `--all-pages` are accepted aliases. `--fields id,price` trims each row. A wrong flag exits 2 with the corrected command in `error.next_step`.
- `olx --json detail LISTING_URL` reads one listing; `olx --json my-ads` and `chats` need the login (exit 3 = log in again). Writes (`reply`, `edit-ad`, `ad-action`, `notification-settings --set`) preview until `--confirm`.
