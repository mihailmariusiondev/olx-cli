---
name: olx-cli
description: Use the olx CLI to search public Romanian real estate listings, read listing details, export rows, or compare observed asking prices.
---

Check `command -v olx`. If needed, install from the checkout with
`uv tool install .`. Run `olx --json doctor`. Public reads need no credentials. Read `olx --help` and command-specific help. Start with
a narrow public search (a town name several places share needs `--county`) and use the returned listing URL for detail. Use
`--all --details` for a complete scoped export. If OLX imposes a cooldown,
wait for it to expire. Run `olx selftest` for fixture-based diagnostics or
`olx selftest --live` to check the public site and local history commands. `snapshot` records observations locally in SQLite
and makes only GET requests to OLX. Use `diff` and `history` offline.

```sh
olx --json search --county Cluj --city Cluj-Napoca --deal rent --limit 5
olx --json search --county Cluj --deal rent --sort price-asc --posted-since 7d
olx detail "$OLX_LISTING_URL" --format jsonl
olx snapshot --county Cluj
```

Own account (chat inbox, own ads, edits): a one-time `olx auth-login --cdp-port PORT
--with-refresh-token` against a Chrome profile only this CLI uses (signed in to www.olx.ro),
after which the CLI renews its 20-minute token by itself over HTTP; `auth-status` says
whether it does. Password login needs a browser (DataDome), so never promise a
browserless first login. Exit 3 means log in again. `counters`, `chats`, `chat`,
`my-ads` and `my-ad` read. `reply`, `mark-read`, `edit-ad` and `ad-action` only print
the exact request until you add `--confirm`; show the preview to the account owner
before confirming. One request at a time; on exit 5 wait for the cooldown.
