# Coverage: OLX.ro site features and their CLI commands

Evidence: the site's route table and page bundles (static), plus one paced capture of the signed-in account pages in the
owner browser on 2026-12-15 (web build `23dfa12a_10520979`), read only. `src/olx_cli/data/endpoints.json` lists the
endpoints behind each command. Statuses: **done** (before this audit), **added** (this audit, read live through a scratch
copy of the working tree, see CHANGELOG), **needs test account** (a write whose request cannot be proven without one;
none exists for OLX, so nothing was sent), **impossible** (the site gives no route without a browser or a payment),
**out of scope** (not real estate, or a site recommendation feature).

## Public pages

| Site feature | Command | Status |
|---|---|---|
| Real-estate search (sale/rent, apartment/house/land, price, surface, rooms, floor, seller, sort, location) | `search` | done |
| Listing page | `detail` | done |
| Price history kept locally; changes between two snapshots | `snapshot`, `diff`, `history` | done |
| Original page payload | `raw` | done |
| Seller's public ad page (`/oferte/user/<slug>/`) | `seller` | added |
| Other categories (cars, jobs, electronics, services, travel) | | out of scope (real estate only) |
| Popular, similar, trending searches and recommendation carousels | | out of scope |
| Business profile and shop pages | | out of scope (not captured; the seller page covers a business seller's ads) |
| Add or remove an ad in the saved list; save or delete a search | | needs test account |
| Start a conversation from an ad; report an ad | | needs test account |
| Show the seller's phone | | impossible (answers only inside a browser challenge flow, `/api/` is disallowed anonymously) |

## Account pages

| Site feature | Command | Status |
|---|---|---|
| Inbox, one conversation, unread counters, mark read, send a text | `chats`, `chat`, `counters`, `mark-read`, `reply` | done |
| Archive, block, delete a conversation; send an attachment | | needs test account |
| My ads by status, one ad with photo order | `my-ads`, `my-ad` | done |
| Change price, description, photo order, main photo | `edit-ad` | done |
| Activate, deactivate, finish, remove an ad | `ad-action` | done |
| Refresh an ad, promote, buy packages, pay | | impossible (payment) / needs test account (free refresh) |
| Post a new ad | | needs test account |
| Saved ads (observed) | `favorites` | added |
| Saved searches | `saved-searches` | added |
| Notification hub list and new count | `notifications` | added |
| E-mail and push notification settings, read and change | `notification-settings` (`--set`) | added (change: needs test account) |
| Profile (name, ids, flags) | `profile` | added |
| Contact details read | `contact-details` | added |
| Contact details, profile, logo, banner edit | | needs test account |
| Change e-mail, password, phone; delete account | | impossible (e-mail or SMS confirmation) |
| Wallet, bonus points, refund balance | `wallet` | added |
| Payment history | `payments` | added |
| Invoices with download links | `invoices` | added |
| Bought ad packages | `packages` | added |
| Invoicing data | `invoice-data` | added (edit: needs test account) |
| OLX Delivery orders as buyer and as seller | `orders --side purchases\|sales` | added |
| Delivery order actions and claims | | needs test account |
| Ratings: counters, to give, given, received | `ratings --tab counters\|pending\|given\|received` | added (give a rating: needs test account) |
| Seller type and posting permission | `seller-type` | added |
| Tax reporting (DAC7) status | `tax-status` | added |
| Identity (KYC) status | `kyc` | added |
| Data-download and forget requests, read | `gdpr-requests` | added (create: out of scope, destructive) |
| Connected apps, read | `connected-apps` | added (disconnect: needs test account) |
| Session | `auth-login`, `auth-status` | done |
| Job-seeker profile and applications, Autovit sync | | out of scope |

<!-- counts:start -->
Rows: 39. Done before the audit 9, added 17, needs test account 6, impossible 3, out of scope 4. A row whose first status is "added" may name a write half that still needs a test account; counted once, by first status.
<!-- counts:end -->

Reads of rows that were empty on the account used for the live proof (`payments`, `invoices`, `orders`, `favorites`,
`saved-searches`, `notifications`, ratings lists, `packages`) are checked against response bodies captured from another
account in the same session; their row shapes are in the offline tests.
