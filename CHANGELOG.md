# Changelog

## Unreleased

- A challenge (captcha) while the session renews no longer leaves the account stopped until somebody signs in again: it is said (exit 5), the cooldown holds, and the first command after it tries again. A challenge page with any status counts as one.
- cli-session 0.2.0: every request is also added to the account's shared count (`~/.config/cli-session/caps.json` can set a cap); a count that cannot be read stops the command with nothing sent.
- What was only in the agent skill is in `olx --help`.
- A refused renewal keeps what OLX answered (time, HTTP status, its error code and words) in the token file and says it in the error message.
- A session no longer ends when its renewal token reaches its maximum life: the CLI signs in again over plain HTTP (`/authorize` with `prompt=none`) with the sign-in cookie that `auth-login` and the renewals read from the user's Chrome profile files. A named profile uses the one its own `auth-login` saved, and `auth-login` also works from the cookie alone. After a refusal or a challenge nothing more is sent until the sign-in changes or `auth-login` runs.
- `auth-login --profile NAME` no longer writes into the token file of the unnamed account (a first login could wipe its session). It records the account id (shown by `auth-login` and `auth-status`) and refuses another account with `wrong_account`, exit 3. It needs a Chrome session that has not expired, or Chrome's sign-in cookie.
- A named profile whose session ended exits 3 and names the `auth-login` to run; it silently became the account Chrome was signed in to.
- A renewal token of Chrome's tab is taken once over all profiles, also by commands and logins at the same time. A profile's saved token still survives a failed renewal, and a broken `auth-NAME.json` of another profile is skipped with a warning.
- A PNG cut inside its header in `--photo-1` is a usage error, exit 2, no longer a traceback.
- `invoices` and `notifications` refuse `--offset` and `--cursor` (exit 2, use `--limit`): they ignored it and answered the first rows again.
- `search --details` keeps the price and currency of the search page when the detail page shows the ad's own currency: `--currency RON` gave EUR rows, and prices outside `--price-min`/`--price-max`.
- `--format csv|jsonl seller SLUG` of an unknown seller prints no rows and exits 0, no longer a traceback.
- A block that says `Retry-After: 0` (or a date already past) still starts a cool-down of one minute at least (it was one second).
- A renewal with the Chrome tab's refresh token that gets no answer is never sent again: a second use would close the Chrome session too.
- A `--posted-since 7d` search resumes from its cursor (every run took it for another search). `unverified` counts ads left out because they do not state a filtered field.
- A missing `curl` is a local error, exit 1: nothing was sent (a confirmed write exited 6).
- A confirmed write OLX answers with 403 or 429 exits 6 (`write_happened: "unknown"`), no longer 5 with `false`: it may have been applied. The cooldown still starts, and one that was already running stays exit 5 (nothing was sent). Every exit 6 has `outcome: "unconfirmed"`, `error.code: "upstream"` and a `next_step` that names the command to read back.
- Once a confirmed write left, whatever stops the command is exit 6: a full disk, a bug, Ctrl+C, SIGTERM, an HTTP 200 that carries an error. The interrupts print the JSON envelope too (exit 1 when nothing was written). A 429 with a JSON body starts the cooldown like any other.
- Every `items` list has `truncated` and `next_cursor`, now also `chats` and `my-ads` (which take `--cursor`). Fix lists that said nothing was cut: `seller --limit`, `invoices`, a full `notifications` answer and a search OLX capped. A cursor that would skip rows or repeat the same page is null.
- A public page cut half-way is a `network` failure (exit 4, retryable), no longer a traceback.
- `cli-session` pin moved: a usage error suggests a word only when it is one slip away.

- Fix false empty answers in `search` and `snapshot`: `--currency` is now sent to OLX, which converts every price (`--currency RON` used to filter out everything, since the list shows EUR). A town or county OLX does not have exits 2 instead of answering `empty`. A `--city` without `--county` names the county that was read, and exits 2 when that town has no ads, since OLX may have picked a namesake.

- HTTP 408 on a write is unconfirmed (exit 6), not a refusal.

- Fix `ad-action`: OLX answers a refused action with HTTP 200 and the reason in `updateAd`, and the CLI said `sent`. It is `rejected` (exit 4) now. Any write whose result is unknown (timeout, 5xx, unreadable answer, GraphQL errors) exits 6 with `write_happened: "unknown"` (it was exit 4 and `true`), and a token renewal that fails first no longer counts as a sent write.

- Live requests are refused outside a mise install (`cli-session`'s installed-copy check runs before every network request, public reads and `curl` calls alike). Requires Python 3.11; new dependency `cli-session`.

- `stats AD_ID`: per-day page views and new conversations of one own ad (the site's "Vezi statisticile" panel, GraphQL `statsHistory`, the last 30 days), with totals.

- `search --county X --city Y` resolves the town inside the county first (the county page, then the town's `slug_ID` page) instead of reading the bare name's page, which was often another county's, before the same two reads: 3 page reads became 2. When the county's first page shows no listing of that town the bare name is still tried. `robots.txt` is now cached for a day (RFC 9309's limit) instead of for `OLX_MAX_AGE`.

- Rule 16 request budget: `search` and `snapshot` stop after 20 network requests per run (200 with `--all`, and for `snapshot`), detail pages included, and return `next_cursor` with `truncated`. `--details` is read inside that budget, one row at a time, so a cut run returns only rows that have their detail. A snapshot cut by the budget is not saved (`snapshot_id` null, a warning). New `--dry-run` on both prints `estimated_requests` and `max_requests` without a request.

- Account pages as commands (`docs/COVERAGE.md` maps every site feature): `profile`, `contact-details`, `wallet`, `packages`, `notification-settings` (`--set KEY=0|1` previews unless `--confirm`), `connected-apps`, `invoice-data`, `gdpr-requests`, `seller-type`, `tax-status`, `kyc`, and the bounded lists `saved-searches`, `favorites`, `payments`, `invoices`, `orders`, `notifications`, `ratings` (`--limit`, `--offset`, `next_cursor`). New public read `seller` for `/oferte/user/<slug>/`.
- Removed the Chrome remote-debugging path: `auth-login` no longer takes `--cdp-port` or `--with-refresh-token`, and the `websocket-client` dependency is gone; the user's Chrome profile Local Storage files are the only bootstrap (the refresh token they hold is kept and renews the session).
- A dead refresh chain or a missing session is replaced from the user's Chrome profile Local Storage write-ahead log (no CDP, no browser). The tab's refresh token is shared with the tab (family-revocation risk documented in the README) and each one is used once.
- Own-account commands: `auth-login`, `auth-status`, `chats`, `chat`, `reply`, `my-ads`, `my-ad`, `edit-ad` (price, description, photo order, replacement of the main photo). Writes preview unless `--confirm`. New dependency `websocket-client`; the commands call `curl` over HTTP/2.
- Browserless renewal: `auth-login --with-refresh-token` keeps the refresh token and the CLI renews its access token over plain HTTP; `--profile` for named accounts; new `counters`, `mark-read`, `ad-action` (activate, deactivate, finish, remove). Password login needs a browser, so the CLI has none.

- Accept `price.regularPrice: null` (swap "Schimb" ads) instead of reporting drift; a mistyped value still exits 4.
- Generate the command reference from CLI help and check it in CI.

- Return data with warnings for missing, null, empty or mistyped optional OLX fields by default. Invalid required fields still exit 4 and report the command and field.
- Validate parsed OLX search and detail responses on every read and report the field path when the response drifts.
- Add offline and paced live `selftest` with isolated local history.
- Audited command coverage. All existing commands serve user tasks or provide a read-only escape hatch.

- `search --sort price-asc|price-desc|newest` (OLX's own `search[order]`) and `--posted-since DATE|Nd` (local filter on `created_utc`).
- A town name several places share plus `--county` now resolves to the town in that county instead of a usage error.
- `--county`/`--city` help no longer suggests Sibiu.

## 0.2.0 (2026-11-29)

- Release files: MIT `LICENSE`, `SECURITY.md`, this changelog, and licence in `pyproject.toml`.

## 0.1.0

- Read-only client with the JSON envelope (schema 2), documented exit codes, offline `doctor`, cool-down on 403/429/challenges and an offline test suite. Earlier history is in git.
