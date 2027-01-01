# OLX.ro CLI

Search public Romanian real estate listings, read details and compare locally
observed asking prices. This unofficial client uses anonymous HTTPS GETs for
public pages. A second set of commands works on your own account (chat inbox,
your ads, ad edits) with a session token copied from your signed-in browser.

## Install

From the checkout on Linux or macOS with Python 3.11 or later:

```sh
git clone https://github.com/mihailmariusiondev/olx-cli.git && cd olx-cli
python3 -m pip install .
```

With [uv](https://docs.astral.sh/uv/), use `uv tool install .` for an isolated
installation. Run `olx doctor --json` to see the installed version and
`olx selftest` to check the packaged fixture reads.

## Examples

```sh
olx search --county Cluj --city Cluj-Napoca --deal rent --limit 3 --json
olx search --county Cluj --deal rent --sort price-asc --posted-since 7d
olx detail "$OLX_LISTING_URL" --format jsonl
olx snapshot --county Cluj --city Cluj-Napoca --json
olx diff --format csv
olx history "$OLX_LISTING_ID" --format jsonl
```

Take the URL and numeric ID from a search result. Search defaults to apartment
sales and up to 40 matches. Use `--county` for ambiguous town names.
The site sometimes requires its exact `slug_ID` for a town. OLX has one land
category, available as `--property land`.

Search uses OLX's requested sort order, which can still show promoted rows
first. `--posted-since` applies a local filter on the first-published date.
`unverified` counts ads left out because they do not state a filtered price, surface or room count.
`--cursor` takes `data.next_cursor` with the original filters. `--all`
deduplicates across pages in one run. Check `data.site_capped` and
`data.metrics.site_visible_count` before treating an export as exhaustive.
`--details` fetches one eligible detail page per row, never to filter.

Every run stops after 20 network requests (pages and detail pages together),
or 200 with `--all`, and returns `data.next_cursor` with `data.truncated`:
pass it to `--cursor` with the same filters to continue. Cached pages cost
nothing. `--dry-run` sends nothing and prints `estimated_requests` and
`max_requests`. The estimate assumes 40 rows per page (no capture of the
page size exists).

Price bounds use the amount OLX shows in its list, which for real estate is in
EUR whatever the ad was priced in. `--currency RON` asks OLX to show (and so
to compare) every price in lei; it hides no ad. `detail` and `--details` show
the ad's own currency. `site_regular_price` and `site_regular_currency` hold
the source payload's second price.
A `--city` name without `--county` reads the town OLX picks among namesakes:
`data.warnings` names its county, and when it has no ads the command exits 2
and asks for `--county`. A town or county OLX does not have exits 2 too. `--rooms 4`
includes the site's four-or-more category. The agency filter uses OLX's
business-seller flag.

A snapshot saves fresh, complete results in one local SQLite transaction.
It may use 200 requests; a larger search comes back `truncated` with
`snapshot_id: null` and is not saved (narrow the filters).
A failed, blocked or capped search leaves the previous history intact.
`diff` compares consecutive snapshots with the same filters and `history`
reads local observations. Both work offline.

## Your own account

```sh
olx auth-login                        # optional: every account command copies the session from the user's Chrome profile files by itself
olx counters --json                   # unread and read conversation counts (cheap to poll)
olx chats --unread --json             # inbox of conversations on your ads (--buying for the others)
olx chat "$CONVERSATION_UUID" --json  # read one conversation
olx reply "$CONVERSATION_UUID" --text "Still available."          # preview only
olx mark-read "$CONVERSATION_UUID"                                # preview only
olx my-ads --status active --json     # status, expiry, views, phone reveals, messages
olx my-ad "$AD_ID" --json             # one ad with its photo order
olx stats "$AD_ID" --json             # views and new conversations per day
olx edit-ad "$AD_ID" --price 90000 --photo-order 2,1,3            # preview only
olx edit-ad "$AD_ID" --description-file new.txt --photo-1 main.jpg --confirm
olx ad-action "$AD_ID" deactivate     # activate | deactivate | finish | remove; preview only
```

**Login.** A password login needs a browser, so this CLI does not do it. It reads the session from the user's Chrome profile
Local Storage files (`OLX_CHROME_PROFILE`, default `~/.config/google-chrome`; no browser, no debugging port):
the newest write-ahead-log entry of the OLX tab gives a fresh access token and its refresh token.
`auth-login` does that on demand and the account commands do it by themselves when the
session is gone. Whenever the 20-minute access token is about to expire, the CLI exchanges the
saved refresh token at `auth.olx.ro/oauth/token` over plain HTTP and saves the rotated token
(`auth-status` shows `renews_itself`). The refresh token is shared with the tab,
so if the tab or the CLI rotates it first the other copy is replayed and Auth0 revokes the whole family (both sessions end);
each tab token is taken once (its hash is kept). Chrome's compacted tables are Snappy-compressed and not read, so when the
newest write left the log the commands exit 3: open olx.ro once in the user's Chrome. Tokens live in
`${XDG_DATA_HOME:-~/.local/share}/olx-cli/auth.json` (mode 0600); `--profile NAME`
or `OLX_PROFILE` keeps a named profile in `auth-NAME.json`.

OLX ends a renewal token about a day after the sign-in, however often it was rotated (Auth0's maximum lifetime). The CLI
then signs in again over plain HTTP: `/authorize` with `prompt=none` and the sign-in cookie of `auth.olx.ro`, which
`auth-login` and the renewals read from the same Chrome profile files (saved as `sign_in` in the token file; nothing is
written to Chrome). A named profile uses the cookie its own `auth-login` saved. Signing out of that account in a browser
ends the cookie too. After a refusal nothing more is sent until the sign-in changes or `auth-login` runs; a challenge or a block only starts the cooldown, and the first command after it tries again.

A saved renewal token stays in its file until OLX answers with the next one, so after an outage or a killed command
the next command tries it again. A tab token is recorded as used before it is sent or saved: no profile takes it from
Chrome a second time, even if the answer was lost. Only `auth-login --profile NAME` fills a named profile, from a
Chrome session that has not expired or from Chrome's sign-in cookie: it asks OLX whose session that is, records the
account id at the first login and refuses any other account later. The unnamed profile follows whichever account Chrome is signed in to.

`reply`, `mark-read`, `edit-ad` and `ad-action` print the exact request and send
nothing unless you pass `--confirm`; `--dry-run` forces the preview. `edit-ad` reads
the edit form first (three read requests) so the preview is the complete request the
site's own form sends. The responses of the write requests, `mark-read`, `ad-action`
and the photo upload (`--photo-1`) were never observed live, so a first real send
should be watched. If a write fails after it may have left (timeout, 5xx, 403, 429, unreadable or
redirect reply, or an `ad-action` answer without a result), the command exits 6 with
`write_happened: "unknown"`: run the read `next_step` names before sending again, after the cooldown if one started.
OLX refuses an `ad-action` with HTTP 200 too; that is `rejected`, exit 4.

The requests go through `curl` over HTTP/2, which must be installed.
The token reaches curl
on stdin, never on the command line. These commands act as the signed-in
user, one request at a time with the shared pacing and cooldown (HTTP 403 or
429 starts a six-hour or one-hour cooldown, exit 5, or 6 when it answered a write). They do not read
robots.txt, which only governs anonymous page reads.

## Configuration

Environment variables override `config` at
`${XDG_CONFIG_HOME:-~/.config}/olx-cli/config`. Copy [config.example](config.example)
there to set cache lifetime. Use `--max-age` to override it for one command.
`OLX_MIN_INTERVAL` raises the minimum request interval. Cache, cooldown and
history use the XDG cache, state and data directories.

`olx doctor --json` is offline. `olx doctor --live --json` reads robots.txt.
The client checks route scope and robots policy on each request, including
redirects. On exit 5, use offline doctor to check policy and cooldown.

## Output

`--json` writes an envelope with `schema_version` (2), `ok`, `outcome`,
`exit_code`, `data`, and `error`. `--format jsonl` or `--format csv` writes
rows. CSV serializes nested values as JSON. Import untrusted listing text
as text in spreadsheets. Search, detail and snapshot write export metrics to
stderr. Rows carry a source URL and retrieval time. `--fields id,price` keeps only those keys of each row
(list commands); `search` is bounded by `--limit` (default 40). Every `items` list
comes with `truncated` and `next_cursor` (null when it cannot be resumed), except `chat`: it prints the messages OLX returns, and whether OLX cuts a long conversation was never observed.

A usage error is an envelope too (exit 2): `error.message` names the bad flag or command as typed and
`error.next_step` is the corrected command when one is close (`olx search --cit X` suggests `--city`). The same
search flags work on olx, storia, publi24 and imobiliare: `--deal`/`--transaction`, `--kind`/`--property`/`--estate`/`--category`
(singular or plural values), `--price-min`/`--min-price` and the other bounds, `--limit`/`--amount`/`--count`, `--all`/`--all-pages`.

Required field failures exit 4 with the command and field path. Missing or
malformed optional fields produce warnings while valid fields stay available.
`--soft-drift` remains accepted for compatibility. `drift` inspects bundled
fixtures offline. `drift --live` checks one public search page and one detail
page. `raw` accepts the supported public read routes on OLX.ro.

- 0 — Success, empty search, missing listing or no prior snapshot
- 1 — Local filesystem or database failure
- 2 — Invalid usage
- 3 — Upstream session required
- 4 — Upstream or response shape failure
- 5 — Access block, cooldown or robots refusal

## Command reference

Run `olx COMMAND --help` for flag descriptions.

```text
usage: olx [-h] [--json] [--format {jsonl,csv}]
       {search,detail,snapshot,diff,history,raw,seller,doctor,drift,selftest,auth-login,auth-status,chats,chat,reply,counters,mark-read,ad-action,my-ads,my-ad,stats,edit-ad,profile,contact-details,wallet,packages,notification-settings,connected-apps,invoice-data,gdpr-requests,seller-type,tax-status,kyc,saved-searches,favorites,payments,invoices,orders,notifications,ratings}
       ...
```

**`search`** — find OLX listings; use --surface-min and --surface-max for area in square metres

```text
usage: olx search [-h] [--json] [--fresh] [--soft-drift] [--max-age SECONDS] [--format
       {jsonl,csv}] [--dry-run] [--deal {sale,rent}] [--property {apartment,house,land}]
       [--county COUNTY] [--city CITY] [--price-min PRICE_MIN] [--price-max PRICE_MAX]
       [--surface-min SURFACE_MIN] [--surface-max SURFACE_MAX] [--currency {EUR,RON}] [--rooms
       ROOMS] [--floor FLOOR] [--seller {private,agency}] [--limit LIMIT | --all] [--cursor
       CURSOR] [--details] [--sort {price-asc,price-desc,newest}] [--posted-since DATE|Nd]
       [--fields A,B]
```

**`detail`** — read a public listing by URL

```text
usage: olx detail [-h] [--json] [--fresh] [--soft-drift] [--max-age SECONDS] [--format
       {jsonl,csv}] url
```

**`snapshot`** — record a complete search in the local SQLite database

```text
usage: olx snapshot [-h] [--json] [--fresh] [--soft-drift] [--max-age SECONDS] [--format
       {jsonl,csv}] [--dry-run] [--deal {sale,rent}] [--property {apartment,house,land}]
       [--county COUNTY] [--city CITY] [--price-min PRICE_MIN] [--price-max PRICE_MAX]
       [--surface-min SURFACE_MIN] [--surface-max SURFACE_MAX] [--currency {EUR,RON}] [--rooms
       ROOMS] [--floor FLOOR] [--seller {private,agency}] [--fields A,B]
```

**`diff`** — compare a local snapshot with the previous one for the same search

```text
usage: olx diff [-h] [--json] [--format {jsonl,csv}] [--snapshot-id SNAPSHOT_ID] [--fields
       A,B]
```

**`history`** — show all local price observations for one numeric listing ID

```text
usage: olx history [-h] [--json] [--format {jsonl,csv}] [--fields A,B] listing_id
```

**`raw`** — GET the original body of an allowed OLX real estate page

```text
usage: olx raw [-h] [--json] [--fresh] [--soft-drift] [--max-age SECONDS] url
```

**`seller`** — a seller's public ad page by slug (the part after /oferte/user/): seller card and one page of ads

```text
usage: olx seller [-h] [--json] [--format {jsonl,csv}] [--page PAGE] [--limit LIMIT] [--fields
       A,B] user
```

**`doctor`** — inspect local configuration, robots.txt and HTTP state

```text
usage: olx doctor [-h] [--json] [--max-age SECONDS] [--live]
```

**`drift`** — check packaged page shapes and optionally verify against OLX

```text
usage: olx drift [-h] [--json] [--soft-drift] [--max-age SECONDS] [--live]
```

**`selftest`** — exercise read commands on fixtures or on public OLX pages

```text
usage: olx selftest [-h] [--json] [--live]
```

**`auth-login`** — copy the signed-in OLX session token from the user's Chrome profile files (the commands also do it by themselves when the session is gone)

```text
usage: olx auth-login [-h] [--json] [--profile PROFILE]
```

**`auth-status`** — show whether a saved session token is still valid (no network)

```text
usage: olx auth-status [-h] [--json] [--profile PROFILE]
```

**`chats`** — list your own chat conversations (needs auth-login)

```text
usage: olx chats [-h] [--json] [--profile PROFILE] [--unread] [--archived] [--buying]
       [--offset OFFSET] [--fields A,B]
```

**`chat`** — read one of your conversations by its UUID

```text
usage: olx chat [-h] [--json] [--profile PROFILE] conversation
```

**`reply`** — send a chat reply; previews unless --confirm

```text
usage: olx reply [-h] [--json] [--profile PROFILE] --text TEXT [--confirm] [--dry-run]
       conversation
```

**`counters`** — unread and read conversation counts (cheap to poll)

```text
usage: olx counters [-h] [--json] [--profile PROFILE]
```

**`mark-read`** — mark a conversation read; previews unless --confirm

```text
usage: olx mark-read [-h] [--json] [--profile PROFILE] [--confirm] [--dry-run] conversation
```

**`ad-action`** — activate, deactivate, finish or remove your ad; previews unless --confirm

```text
usage: olx ad-action [-h] [--json] [--profile PROFILE] [--confirm] [--dry-run] ad_id
       {activate,deactivate,finish,remove}
```

**`my-ads`** — list your own ads with status, expiry and view counts

```text
usage: olx my-ads [-h] [--json] [--profile PROFILE] [--status
       {active,waiting,unpaid,finished,moderated}] [--limit LIMIT] [--offset OFFSET] [--fields
       A,B]
```

**`my-ad`** — read one of your own ads by numeric ID, with photo order

```text
usage: olx my-ad [-h] [--json] [--profile PROFILE] ad_id
```

**`stats`** — per-day views and conversations of one of your ads (last 30 days)

```text
usage: olx stats [-h] [--json] [--profile PROFILE] ad_id
```

**`edit-ad`** — change price, description or photos of your ad; previews unless --confirm

```text
usage: olx edit-ad [-h] [--json] [--profile PROFILE] [--price PRICE] [--description
       DESCRIPTION | --description-file DESCRIPTION_FILE] [--photo-order PHOTO_ORDER]
       [--photo-1 FILE] [--confirm] [--dry-run] ad_id
```

**`profile`** — your account profile (name, ids, business flag)

```text
usage: olx profile [-h] [--json] [--profile PROFILE]
```

**`contact-details`** — the contact details your ads use (name, phone, city)

```text
usage: olx contact-details [-h] [--json] [--profile PROFILE]
```

**`wallet`** — wallet, bonus points and refund balances

```text
usage: olx wallet [-h] [--json] [--profile PROFILE]
```

**`packages`** — your bought ad packages with slots left and expiry

```text
usage: olx packages [-h] [--json] [--profile PROFILE]
```

**`notification-settings`** — read your e-mail and push notification settings; --set KEY=0|1 changes them (previews unless --confirm)

```text
usage: olx notification-settings [-h] [--json] [--profile PROFILE] [--set KEY=0|1] [--confirm]
       [--dry-run]
```

**`connected-apps`** — apps connected to your account

```text
usage: olx connected-apps [-h] [--json] [--profile PROFILE]
```

**`invoice-data`** — your saved invoicing data

```text
usage: olx invoice-data [-h] [--json] [--profile PROFILE]
```

**`gdpr-requests`** — your data-download and forget requests

```text
usage: olx gdpr-requests [-h] [--json] [--profile PROFILE]
```

**`seller-type`** — private or business seller status and posting permission

```text
usage: olx seller-type [-h] [--json] [--profile PROFILE]
```

**`tax-status`** — DAC7 tax-reporting status of your account

```text
usage: olx tax-status [-h] [--json] [--profile PROFILE]
```

**`kyc`** — identity (KYC) verification status for payments

```text
usage: olx kyc [-h] [--json] [--profile PROFILE]
```

**`saved-searches`** — your saved searches

```text
usage: olx saved-searches [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT]
       [--offset OFFSET]
```

**`favorites`** — your saved (observed) ads

```text
usage: olx favorites [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT]
       [--offset OFFSET]
```

**`payments`** — your payment history

```text
usage: olx payments [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT] [--offset
       OFFSET]
```

**`invoices`** — your invoices with their download links

```text
usage: olx invoices [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT] [--offset
       OFFSET]
```

**`orders`** — OLX Delivery orders, as buyer (purchases) or seller (sales)

```text
usage: olx orders [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT] [--offset
       OFFSET] [--side {purchases,sales}]
```

**`notifications`** — your notification-hub entries and the new-notification count

```text
usage: olx notifications [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT]
       [--offset OFFSET]
```

**`ratings`** — your ratings: counters, pending to give, or given

```text
usage: olx ratings [-h] [--json] [--profile PROFILE] [--fields A,B] [--limit LIMIT] [--offset
       OFFSET] [--tab {counters,pending,given,received}]
```

## Development

```sh
uv sync --locked
uv run --locked pytest
```

The tests disable sockets. `olx selftest --live` performs paced public reads
and uses a temporary history database.

See the [changelog](CHANGELOG.md), [MIT license](LICENSE) and
[security reporting instructions](SECURITY.md).
