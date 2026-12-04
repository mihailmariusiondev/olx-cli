---
name: olx-cli
description: Use the olx CLI to search public Romanian real estate listings, read listing details, export rows, or compare observed asking prices.
---

Check `command -v olx`. If needed, install from the checkout with
`uv tool install .`. Run `olx --json doctor`. No credentials are required. Read `olx --help` and command-specific help. Start with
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
