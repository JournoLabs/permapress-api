# PermaPress API

Server companion to the PermaPress client at [`../permapress`](../permapress)
([permapress.xyz](https://permapress.xyz)). Cookiecutter Django + uv + Celery.

| path | what |
| --- | --- |
| `config/` | Django settings, URLs, Celery, ASGI |
| `permapress_api/users/` | Staff User model for Django admin (no public account pages) |
| `permapress_api/billing/` | Stripe + SIWE → wallet JWT (`/api/auth/*`, `/api/billing/*`) |
| `permapress_api/beta/` | Private beta invite codes (`/api/beta/redeem`, `/api/beta/status`) |
| `permapress_api/emails/` | Maizzle-built templates + staff gallery (`{ADMIN_URL}email-templates/`) |
| `permapress_api/auto_publish/` | Premium RSS → Post map pipelines (`/api/auto-publish/*`) |
| `permapress_api/handles/` | Short `/@{handle}` addresses for an account's pages (`/api/handles/*`, permapress 0281, 0303) |
| `permapress_api/uploads/` | What each wallet may upload through the gateway (`/api/publish/*`, permapress 0354) |
| `permapress_api/ops_auth/` | Traefik ForwardAuth (staff session) for Flower / dashboard |
| `services/emails/` | Maizzle email authoring + `Press*` component kit (`just emails`) |
| `services/feed-ingest/` | Internal Node applyMapping + HTML extract sidecar (Docker network only) |
| `services/feed-publish/` | Internal Node Seed session-key publish sidecar (Docker network only) |
| `services/key-signer/` | Auto-publish session keys in AWS KMS: a Lambda that creates, signs with and disables them (its own AWS account; see its README) |
| `services/feed-fixture/` | Dev-only local RSS feed for testing Auto-publish (started by `just up`) |
| `services/seed-gateway-proxy/` | Path B Hyper gateway proxy (`/api/seed-gateway/*`) for the hosted SPA. Port 1985 is public: it forwards only the paths in `src/routes.js` and charges uploads through Django. Port 1995 charges nothing and is for our own containers |
| `compose/` | Local and production Docker images / entrypoints |
| `../permapress` | SPA, desktop, site, Imprint docs, Bun `apps/billing-api` prototype |

## Product boundary

The client is **local-first**: wallet connect (Thirdweb), drafts, and publish runs (Arweave + EAS)
happen in the browser or Electron. Public pages are rendered by the Reader, `apps/reader`, via
`@seedprotocol/query`.

**This API handles what cannot stay in the client:**

1. **Stripe billing** — Checkout, Customer Portal, webhooks; premium = subscription `active` or
   `trialing` for a wallet (later also publication-scoped claims).
2. **Premium pipelines** — first ship is RSS feed URL + field map → poll → start a Seed publish
   run when a new item appears
   ([0089](../permapress/docs/imprint/decisions/0089-compose-elsewhere-rss-is-premium.md)).
   App: `permapress_api.auto_publish` + internal `services/feed-ingest` (applyMapping + page HTML
   extract) + `services/feed-publish` (session-key seal via `@seedprotocol/publish`). Save
   stores the map paused; Turn on enrolls a ManagedAccount publish-automation grant and sets
   `enabled: true`; `publish_feed_item` seals mapped bags. `compose_property_bag` applies derive
   (slug from title) and assemble (named-block html) after extract / file, mirroring the SPA
   helper. Assemble picks the archive's fields in Python and has feed-ingest `/archive` write
   the h-entry with a generated bundle of the SPA's `archive.ts`, so the bytes match
   ([0177](../permapress/docs/imprint/decisions/0177-the-archive-is-written-by-the-spec.md);
   regenerate with `bun scripts/gen-derive-assemble-parity.ts` in `../permapress`); `map_run` **holds** (status `held`) any bag missing `title`, `slug` or `html` instead
   of sealing it. Run test dry-runs map+resolve without
   sealing ([0118](../permapress/docs/imprint/decisions/0118-save-test-turn-on.md)). Resolve jobs
   run inside `map_run` / test via `apply_resolve_mappings` — **not** the SPA.
3. **Operational config** — feed pipelines keyed by Django id, with `publicationSeedUid` as a
   field (many maps per publication). Theme overlay / claim lookup stay keyed by publication
   uid. Held here, **not** sealed to Arweave
   ([0128](../permapress/docs/imprint/decisions/0128-pipeline-id-is-django.md),
   [schema-gaps](../permapress/docs/imprint/schema-gaps.md)). Pipelines and automation grants
   carry `chain_id`; every lookup goes through `.on_this_chain()` (`settings.CHAIN_ID`, env
   `CHAIN_ID`, default OP Sepolia). One grant per wallet per chain. A run on another chain is
   skipped, and feed-publish refuses a `/publish` whose `chainId` isn't its own
   ([0156](../permapress/docs/imprint/decisions/0156-cache-keys-name-the-chain.md)).
4. **Email / newsletter tooling** for authors (transactional + future send jobs). Do **not** add
   email capture or newsletter signup on published pages — that is refused in Imprint.
5. **Seed gateway Hyper Path B** — always-on Node proxy (`createGatewayProxy`) so the Vercel SPA
   can reach the operator Arweave gateway over Hyper without Holepunch in the browser.

Do not re-implement the editor, public compositor, or operator tunnel serve here. The Path B
HTTP proxy is intentional; the operator Hyper key stays on this host only.

## Billing contract with the SPA

The SPA calls `VITE_BILLING_API_BASE_URL` (see `packages/app/src/helpers/billingApi.ts`). Today
that is Bun `apps/billing-api`. Prefer **compatible** routes when porting:

| Method | Path | Auth |
| --- | --- | --- |
| `GET` | `/health` | none |
| `GET` | `/api/version` | none — `/health` under `/api/`, read by Settings and the app's feature checks: `ok`, `sha`, `version`, `seedSdk` (permapress 0260), `chainId`, `environment` and `capabilities`, the features on here (see `features.json` under Branches) |
| `GET` | `/api/auth/payload` | none (Thirdweb Auth payload for address + chainId). Limited with `/api/auth/login`, below |
| `POST` | `/api/auth/login` | SIWE signature → JWT (`sub` = lowercased wallet) |
| `GET` | `/api/auth/features` | Bearer JWT — `{ features }`, the tester-only flags on here that staff ticked for this wallet ([0305](../permapress/docs/imprint/decisions/0305-a-flag-can-be-on-for-testers-only.md)); flags on for everyone aren't listed. `Cache-Control: no-store` |
| `GET` | `/api/billing/status` | Bearer JWT |
| `POST` | `/api/billing/checkout` | Bearer JWT — `{ successUrl, cancelUrl }` opens Premium's subscription Checkout. With `purchase: "handle"`, `handle` and `seedUid`, a one-time payment Checkout at `STRIPE_HANDLE_PRICE_ID` for any wallet, after the claim's checks (400, 409 taken, 422, 503); 404 where the `handles` flag is off ([0303](../permapress/docs/imprint/decisions/0303-a-handle-costs-ten-dollars-once.md)) |
| `POST` | `/api/billing/portal` | Bearer JWT — `{ returnUrl }` → `{ url }`. 400 without a `returnUrl`, or when the wallet has no Stripe customer or one Stripe doesn't know; 500 `{ error }` when Stripe fails |
| `POST` | `/api/webhooks/stripe` | Stripe signature |
| `POST` | `/api/beta/redeem` | none — invite code → beta JWT |
| `GET` | `/api/beta/status` | Bearer beta JWT (`typ: beta`) |
| `GET` | `/api/auto-publish/pipelines` | Bearer JWT or support token (0219) — list pipelines for wallet |
| `POST` | `/api/auto-publish/pipelines` | Bearer JWT or support token (0219) + premium — create (body includes `publicationSeedUid`, optional `publicationName` for email). With `createKey`, a repeat from the same wallet returns the pipeline that key made, 200 instead of 201, changing nothing and reading no baseline. The body is ignored, so the client `PUT`s it when it may have changed. Same feed and publication under another key is a new pipeline ([0128](../permapress/docs/imprint/decisions/0128-pipeline-id-is-django.md)). `feedUrl` may be `""` while the pipeline is off, for a site with no feed; a missing `feedUrl` is 400. `enabled` is `true` or `false`, off when absent, here and on `PUT`; anything else is 400 |
| `GET`/`PUT` | `/api/auto-publish/pipelines/:id` | Bearer JWT or support token (0219), + premium on PUT — read / update by Django id. PUT answers 409 `{ error }`, saving nothing, when `publicationSeedUid` names another publication while a Re-publish that isn't done, cancelled or failed uses the feed; the same uid, or none, saves. Support turning off a feed that is on never gets this 409, since the rest of its body is ignored |
| `DELETE` | `/api/auto-publish/pipelines/:id` | Bearer JWT (owner only; a support token is refused), no premium — removes the pipeline and its runs; published posts stay ([0158](../permapress/docs/imprint/decisions/0158-delete-auto-publish-is-a-delayed-commit.md)). 204, or 409 `{ error }` while a run is in flight ([0263](../permapress/docs/imprint/decisions/0263-a-run-past-its-time-does-not-block-delete.md)) or a Re-publish that isn't done, cancelled or failed uses the feed |
| `GET` | `/api/auto-publish/pipelines/:id/runs` | Bearer JWT or support token (0219) |
| `POST` | `/api/auto-publish/pipelines/:id/runs/:runId/retry` | Bearer JWT or support token (0250) + premium — re-map a `held` / `failed` item with the current map and When; keeps `item_key`. 409 for a run that isn't `held` or `failed` (a stalled Re-publish run may go) or that has `needs_check`, and while off (`enabled` false). A Re-publish run answers to its Re-publish instead of `enabled` and When: 409 while that is paused or once cancelled, and 403 `support_republish` to support |
| `POST` | `/api/auto-publish/pipelines/:id/runs/:runId/cancel` | Bearer JWT (owner only), no premium — take a queued (`awaiting_signer`) run out of the publish queue; it goes back to `held`; 409 once `publishing` ([0248](../permapress/docs/imprint/decisions/0248-a-held-item-publishes-when-asked-one-at-a-time.md)) |
| `PUT` | `/api/auto-publish/pipelines/:id/authors` | Bearer JWT or support token (0219) + premium — replace the authors lookup `entries` only; never pauses and releases nothing ([0185](../permapress/docs/imprint/decisions/0185-assigning-a-name-is-not-a-map-edit.md), [0248](../permapress/docs/imprint/decisions/0248-a-held-item-publishes-when-asked-one-at-a-time.md)); 409 without an authors lookup |
| `POST` | `/api/auto-publish/pipelines/:id/release` | Bearer JWT or support token (0250) + premium — `{ heldAuthor }`: try again every run held for that name that the pipeline can now publish, oldest first; only when the author asks (0248); 409 while off (`enabled` false), unless a Re-publish run held for the name can go. Support never releases a Re-publish run: 403 `support_republish` when those are the only runs held for the name |
| `GET` | `/api/auto-publish/pipelines/:id/updates` | Bearer JWT or support token — changes in the feed to items the pipeline published, newest 50, `?status=` to filter (`settling`, `checking`, `held`, `awaiting_signer`, `publishing`, `sealed`, `failed`, `left`, `skipped`). `checking` waits for the feed's site to be read for the link back (0345), and `error` says when the site can't be read. A held one has `holdReason`: `ask`, `shrank` (the body lost more than half its text), `many` (more than five items changed in one poll), `owner_edited`, `head_unknown` (published before heads were recorded), `missing` or `link` (the site doesn't link back, or can't be read: `error` has the sentence) ([0269](../permapress/docs/imprint/decisions/0269-an-item-that-changes-in-the-feed-publishes-an-update.md)). It and the two below answer 404 where the `feed-item-updates` flag is off |
| `POST` | `/api/auto-publish/pipelines/:id/updates/:updateId/publish` | Bearer JWT or support token + premium — **Publish update** on a held change, or Try again on a failed one: queues it as a `patch`, past the Ask me, shrink and many holds. It still needs the link back: when the last pass is over 24 hours old it answers `checking`. `owner_edited` and `head_unknown` are the owner's alone (403 for support); support otherwise needs Turn on and an active grant, as Try again. 409 while off, when it is neither held nor failed, when it has `needsCheck`, or when the item changed again since |
| `POST` | `/api/auto-publish/pipelines/:id/updates/:updateId/leave` | Bearer JWT or support token, no premium — **Leave it**: the post keeps what it has, and the next change in the feed opens a new one. 409 once publishing, or in `checking` when an earlier try may still land |
| `POST` | `/api/auto-publish/pipelines/:id/check` | Bearer JWT (owner only) + premium — Check now: poll this feed immediately; 409 while off (`enabled` false), 429 + `nextCheckAt` inside `FEED_CHECK_NOW_COOLDOWN_SECONDS` (scheduled polls count) ([0152](../permapress/docs/imprint/decisions/0152-check-now.md)) |
| `POST` | `/api/auto-publish/pipelines/:id/test` | Bearer JWT or support token + premium — dry-run map+resolve of the item at `itemIndex`, no seal ([0118](../permapress/docs/imprint/decisions/0118-save-test-turn-on.md)). The answer carries `outcome` (`publish`, `hold`, `skip`, `fail`), `reason` (the held or failure sentence), `field` (the property behind a hold: `authors`, `title`, `slug`, `html`) and `unmet` (for a skip, the indexes of the When conditions the item didn't meet), beside `run` (a `Tested` run), `bag`, `missing` and `skipped`, and `update`: for an item already published, `{ publishedAt, seedUid, changedFields, action }`, what changed and what `onItemChange` would do with it ([0269](../permapress/docs/imprint/decisions/0269-an-item-that-changes-in-the-feed-publishes-an-update.md)), else null; a skip has no run, bag or `missing`. With `testId` (a UUID) and `item: { guid?, id?, link? }`, requests that share the `testId` read one copy of the saved feed, kept 10 minutes; the item is found by its key, and `itemIndex` settles a shared key or stands in for a missing one; it writes no run and returns `{ outcome, reason, field, unmet, heldAuthor, bag, missing }`, with each mapped file's address in `bag` instead of its bytes. An item that has left the feed is a `fail`. The feed and every page and file the map reads share 25 s: past it the answer is 503 and no run is saved, except that with `testId` an item whose own pages and files run out of time is a `fail` with a sentence saying so (a `hold` when its author is held), so the other items still get theirs. With `testId`, also 400 for a `testId` that isn't a UUID, a pipeline with no feed or an address feed-ingest refuses, and 502 when the feed can't be read |
| `POST` | `/api/auto-publish/links` | Bearer JWT or support token (0219) + premium — `{ feedUrl, publicationSeedUid }` → the feed's link back ([0345](../permapress/docs/imprint/decisions/0345-a-feed-publishes-only-while-its-site-links-back.md)): `{ id, site, siteUrl, ownPage, namesMany, state, passed, checkedAt, pages, error, passedAt, foundOn, phrase, phraseExpiresAt, … }`. `state` is `not_checked`, `checking`, `passed`, `not_found` or `failed`; `passed` is the last answer about the site, whatever a check now running or a chain that can't be read says. The first call reads the feed (502 when it can't). A phrase that expired unfound is replaced here. Every links endpoint answers 404 where the `feed-link-back` flag is off for the wallet |
| `GET` | `/api/auto-publish/links/:id` | as above — the same body, to poll while `state` is `checking` |
| `POST` | `/api/auto-publish/links/:id/check` | as above — 202, queues a check of the site; 409 while one runs |
| `POST` | `/api/auto-publish/preview` | Bearer JWT or support token (0219) + premium — `{ feedUrl }` → `{ xml, channelTitle }`. 400 for an address feed-ingest refuses (not http(s), or not public) or a feed past 20 MB, 502 when the feed can't be read |
| `POST` | `/api/auto-publish/resolve` | Bearer JWT or support token + premium — probe `{ url }` for the feed map sample ([0113](../permapress/docs/imprint/decisions/0113-feed-map-resolve-is-a-source.md)): `{ class, contentType }`, `class` one of `html`, `image`, `audio`, `video`, `unknown`. A page adds `extractHtml`, a file adds `mediaProxyUrl` (a resolve-media path) unless resolve-media doesn't serve its type, and a probe that fails adds `error` and still answers 200. 400 without `url` |
| `GET` | `/api/auto-publish/resolve-media/:token` | none — the opaque token is the auth, since `<img>` and `<audio>` can't send a Bearer header. The file's bytes, `Cache-Control: private, max-age=60`, `nosniff` and a sandboxing `Content-Security-Policy`. Serves only the raster image, audio, video, PDF and octet-stream types in `media_cache.SERVED_MEDIA_TYPES`, under the listed name and never the remote host's string; SVG isn't one. A token lasts 10 minutes, then 404 |
| `GET` | `/api/auto-publish/automation` | Bearer JWT — grant status |
| `POST` | `/api/auto-publish/automation/prepare` | Bearer JWT + premium — create/rotate session key. 503 `{ error }` when the key signer can't make one; the grant is unchanged |
| `POST` | `/api/auto-publish/automation/confirm` | Bearer JWT + premium — store authorization UID |
| `POST` | `/api/auto-publish/automation/revoke` | Bearer JWT, no premium — mark revoked and turn off every pipeline the wallet has on this chain; optional body field `disablePipelines: false` leaves them on. `{ status: "missing", needsEnroll: true }` when there is no grant. Never behind Premium, so a lapsed owner can remove the key |
| `GET` | `/api/auto-publish/keys-to-remove` | Bearer JWT — `{ keys }`, the wallet's open keys to remove on this chain, oldest first ([0301](../permapress/docs/imprint/decisions/0301-an-exposed-key-is-removed-by-its-owner-from-one-notice.md)), each `{ id, managedAddress, sessionKeyAddress, authorizationUid, expiresAt, checked }`. Reading closes the records past `expiresAt` and those the chain shows gone; `checked: false` means the chain read failed and the record stays open. 404 where the `owner-removes-key` flag is off |
| `POST` | `/api/auto-publish/keys-to-remove/:id/check` | Bearer JWT — after the owner's wallet step: `{ closed }`, true when the chain shows the key gone, which closes the record. 404 for an id that isn't one of the wallet's open records on this chain, 503 when the chain can't be read, 404 where the `owner-removes-key` flag is off (0301) |
| `POST` | `/api/migrations` | Bearer JWT + premium — start a Re-publish: `{ publicationSeedUid, sourceUrl, pipelineId? }` → 201 with the link-back phrase. 400 for an address that can't be a site (the reason in `error`), a missing uid, a publication the wallet or its managed account didn't attest, or a pipeline that isn't the wallet's for that publication on this chain; 503 when the chain can't be read; 409 `{ error, migrationId }` while the wallet has one for the same site (scheme and `www.` ignored) that isn't done, cancelled or failed. Every `/api/migrations` endpoint answers 404 where the `archive-migration` flag is off, 401 to a support token and 403 without Premium, except Cancel and the four reads marked *no premium* |
| `GET` | `/api/migrations?pipelineId=` | Bearer JWT, no premium — `{ migrations }`, the wallet's Re-publishes on this chain, for one pipeline when `pipelineId` is given (400 when it isn't a number) |
| `GET` | `/api/migrations/:id` | Bearer JWT, no premium — the Re-publish: status, link-back state, `counts` (`found`, `inspected`, `excluded` by reason, `total`), the discovery log, `selection` and `selectionCounts`, `pausedReason`, `approvedCount` and `progress` (`approved`, `waitingTurn`, `publishing`, `published`, `alreadyPublished` (another run sealed it), `waitingElsewhere` (another run holds it unsealed), `waitingForYou`, `didntPublish`, `lastPublishedAt`, `feedAhead`); 404 for another wallet's |
| `POST` | `/api/migrations/:id/verify` | Bearer JWT + premium — check the link-back now: 202, queues the check; a new phrase replaces an expired one. 409 unless the status is `verifying` or `failed` (which goes back to `verifying`), and while a check is running |
| `GET` | `/api/migrations/:id/candidates` | Bearer JWT, no premium — `{ candidates, next }`, newest first (undated last), filtered by `state`, `reason`, `from`, `to` (days); `limit` 1–500, default 100; `cursor` is the last page's `next`. Re-judges When first. Each candidate carries `heldName` and `duplicateOf` (`by`: `auto-publish` or `re-publish`) |
| `POST` | `/api/migrations/:id/sources` | Bearer JWT + premium — `{ listingUrls?, urls? }`: pages to read for links, and posts to add. 202; 400 `{ refused: [{ url, reason }] }` when any is off the site, adding none; 409 before the link-back has passed or once approved |
| `PUT` | `/api/migrations/:id/selection` | Bearer JWT + premium — `{ mode, from?, to?, picked?, unassignedAuthor?, unassignedAuthorRef?, unassignedAuthorName? }`: `mode` is `all`, `window` (with `from` and `to` days) or `manual` (with `picked`, candidate ids; a paywalled post is a 400). `unassignedAuthor` (`hold`, `as_identity`, `name_only`; null clears it) overrides the pipeline's rule for this Re-publish. 409 until Inspect has finished |
| `POST` | `/api/migrations/:id/test` | Bearer JWT + premium — `{ candidateId }`: Run test on one post, reading its page and mapping it as it would publish; `{ run, bag, missing, rawItem }`, a `Tested` run, nothing sealed; `rawItem` is the flattened item the map read. An address feed-ingest refuses is a `Tested` run with its sentence as `error`. 409 for a page that isn't a post we can read, 503 while the host asks us to wait, can't be reached, or the page and whatever else the map reads (another page, a file) take more than 25 s in all, saving no run |
| `GET` | `/api/migrations/:id/sample?index=` | Bearer JWT + premium — `{ rawItem, candidateId, index, count }`: the `index`-th (default 0, clamped to the last) inspected, approved or queued post, newest first with undated last, read as a feed item through the host's turn, for Setup when the pipeline has no feed. Cached per post for 10 minutes. A page that can't be read answers its Inspect fields without `content:encoded`. 409 before Inspect has finished, 404 with no such post, 503 while the host asks us to wait, can't be reached or takes more than 25 s to read, caching nothing |
| `GET` | `/api/migrations/:id/tests` | Bearer JWT, no premium — `{ tests }`, newest first: each `run`, its `candidateId` and `sinceMapChange` |
| `GET` | `/api/migrations/:id/approval` | Bearer JWT + premium — the batch the wallet would sign now: `count`, `listHash`, `candidateIds`, `canonicalUrls`, `heldNames` (`[{ name, count }]`), `standInNames` (always empty for now), `message` (the text to `personal_sign`), `issuedAt`, `testedSinceMapChange`, `limits` and `blockers` (`paused`, `nothing_selected`, `needs_test`, `over_limit`, `grant_inactive`) |
| `POST` | `/api/migrations/:id/approve` | Bearer JWT + premium — `{ expectedCount, listHash, message, signature }`, the batch as `…/approval` gave it, signed by the wallet. 400 `bad_request` for a missing or mistyped field. Checks the signature first (400 `bad_message` without its `Issued:` time, 400 `bad_signature`, 403 `wrong_signer`, 409 `signature_expired` past 30 minutes), then the link-back again (409 `link_gone`, 503 `link_unchecked` when the site can't be read or its address is refused), then the batch (409 `paused` while paused, 409 `not_ready` before Inspect has finished or once cancelled or failed, 409 `publication_changed` when the pipeline now has another publication, 409 `list_changed` with `count`, `listHash`, `added` and `removed`, or a blocker's code). 201 `{ approval, migration }`; the same batch again is 200 |
| `POST` | `/api/migrations/:id/pause`, `…/resume` | Bearer JWT + premium — pause a running Re-publish (the post publishing finishes), else 409 `not_running`; resume a paused one, else 409 `not_paused`, 409 `needs_test` when the map changed since the pause and `grant_inactive` without an active key |
| `POST` | `/api/migrations/:id/cancel` | Bearer JWT, no premium — stop it for good, so a lapsed owner can; 409 `ended` once done, cancelled or failed |
| `GET`/`PUT` | `/api/auto-publish/support-access` | Bearer JWT (owner only; a support token is refused) — the owner's support access switches `{ enabled, canCreate, canTurnOn }`; 404 for a wallet that was never Premium ([0219](../permapress/docs/imprint/decisions/0219-support-edits-auto-publish-until-the-owner-revokes.md)) |
| `GET` | `/api/auto-publish/support/session` | Support token only (the owner gets 403 `support_only`) — what support mode draws from: `{ ownerAddress, attesters, staffName, canCreate, canTurnOn, premium, grantActive }`; `attesters` is the wallet plus its managed accounts, which the app reads the owner's records by; 403 `support_access_off` once the owner turns access off |
| `PUT` | `/api/auto-publish/managed-account` | Bearer JWT (owner only) — `{ managedAddress }`, the managed account that attests the owner's records, sent by the app at billing sign-in; 204 |
| `GET` | `/api/support-requests/current` | Bearer JWT (owner only; a support token gets 401) — `{ request }`, the wallet's open support request ([0261](../permapress/docs/imprint/decisions/0261-a-support-request-is-one-press-by-the-owner.md)) or null: `{ id, createdAt, seenAt, actions }`, each action in the owner's words with its `done`. Reading re-runs each action's check, so a request the owner already settled closes and reads null |
| `POST` | `/api/support-requests/:id/seen` | Bearer JWT (owner only) — the app opened the request, for the admin's status: `{ seenAt }`. 404 for an id that isn't this wallet's request on this chain (0261) |
| `POST` | `/api/support-requests/:id/report` | Bearer JWT (owner only) — `{ action, ok, error? }`, what the owner's app did with one action: `{ done, requestDone }`. `done` is the server's own check, not the report. 400 for an action not in the request, a non-boolean `ok` or a non-string `error`, 404 as for `seen` (0261) |
| `GET`/`PUT` | `/api/notifications` | Bearer JWT (owner only) — `{ address, preferences: { supportChanges, supportRequests, republish, feedLink } }`; the address is the Stripe customer's, read live ([0221](../permapress/docs/imprint/decisions/0221-notifications-are-settings-and-email.md)) |
| `POST` | `/api/publish/passes` | Bearer JWT, no premium — `{ bytes? }` → 201 `{ pass, allowance }`, the pass one publish uploads with, good for `UPLOAD_PASS_DAYS` (30). 403 `{ error, code, allowance }` when it doesn't fit: `allowance` (the wallet's own) or `shared` (every wallet without Premium together). 400 for `bytes` that isn't a whole number, 429 past 60 an hour. This and the next answer 404 where the `publish-allowance` flag is off ([0354](../permapress/docs/imprint/decisions/0354-publishing-has-a-monthly-upload-allowance.md)) |
| `GET` | `/api/publish/allowance` | Bearer JWT, no premium — `{ usedBytes, limitBytes, freesAt }` over the last 30 days; `freesAt` is when the oldest upload stops counting, null when none counts |
| `POST` | `/internal/uploads/reserve`, `/internal/uploads/:id/settle` | `X-Upload-Meter-Secret` (`UPLOAD_METER_SECRET`), else 404 — seed-gateway-proxy charges an upload before sending it on, then says how it ended. A refused one names the status the app sees: 401 no usable pass, 402 over the allowance, 429 the shared limit or the address's 60 an hour |
| `GET`/`POST` | `/notifications/off/<token>`, `POST /notifications/on/<token>` | none — the unsubscribe link's page ([0223](../permapress/docs/imprint/decisions/0223-a-notification-is-turned-off-by-its-own-link.md)). `GET` never changes anything; `POST` (the button, or the mail client's `List-Unsubscribe-Post`) turns the email off |
| `POST` | `/api/portfolio/resolve` | Bearer JWT, no premium — probe a link for a portfolio clip: `state` (`ok`, `unreadable`, `gone`), `kind`, title, outlet, date, image and file behind the resolve-media proxy, html for the saved copy (0197, 0199). A page to visit is `kind: site`: no html, no date, the host as outlet, its icon when it has no og:image (0210) |
| `POST` | `/api/portfolio/images` | Bearer JWT, no premium — the images a clip's page offers, for *Change image* (0266): `candidates` (at most eight, each `imageUrl` behind the resolve-media proxy, `source`, `icon`, `width`, `height`) and `skipped`, the smaller images left out. Previews, then icons of 64px or more, then body images of 200px or more; the host's home page (`source: home-page`) only when the page offers nothing |
| `GET` | `/api/fetch-text?url=` | Bearer JWT, no premium: any wallet that signs in ([0235](../permapress/docs/imprint/decisions/0235-web-bring-in-fetches-through-permapress-api-signed-in.md)). Limited, below — a page's HTML as `text/plain` for the web app's Bring-in (desktop fetches it itself). Connects only to public addresses: every address the host resolves to is checked, the socket opens to the checked address, and each redirect hop is checked again. 5 MB decoded, 20 s total; 400 for a refused URL, 413, 504, 502 with `upstreamStatus` |
| `GET` | `/api/handles/check?handle=` | Bearer JWT, no premium — `{ handle, answer, reason }`: `available`, `taken`, `reserved` or `invalid`, lowercased as typed ([0283](../permapress/docs/imprint/decisions/0283-a-handle-is-never-given-to-another-account.md)). Taken says nothing about who holds it. Every handles endpoint answers 404 where the `handles` flag is off |
| `GET`/`POST` | `/api/handles` | Bearer JWT — list `{ handles, included, used, purchaseAvailable }`, each row with `kind` (`included` or `bought`), `changesLeft` and `nextChangeOn`; `used` counts the included claim, retired or not. POST `{ handle, seedUid }` makes Premium's one included claim per account: 201, 400 invalid or reserved, 402 `purchase_required` without Premium or once the included claim is used (any other handle is bought through `/api/billing/checkout`), 409 taken, 422 the target fails, 503 a chain read failed ([0281](../permapress/docs/imprint/decisions/0281-a-handle-is-a-short-address-the-account-holds.md), [0303](../permapress/docs/imprint/decisions/0303-a-handle-costs-ten-dollars-once.md)) |
| `PATCH`/`DELETE` | `/api/handles/:handle` | Bearer JWT, no premium — PATCH `{ seedUid }` points it elsewhere, same target check; three counted changes in any 365 days, else 409 `no_changes_left` with `nextChangeOn`. A move back to the previous page inside 60 s is the toast's Undo and uncounts that change; a move away from a page that no longer checks out isn't counted. DELETE is Undo of an included claim, only in its first 60 s (else 409 `undo_expired`); a bought claim answers 409 `bought`. Both answer 409 `retired` for a retired handle ([0285](../permapress/docs/imprint/decisions/0285-handles-live-in-settings-and-on-the-page.md), [0303](../permapress/docs/imprint/decisions/0303-a-handle-costs-ten-dollars-once.md)) |
| `GET` | `/api/handles/:handle/resolve` | none — `{ seedUid, schema }` for the site's `/@` route; 404 for an unknown handle, another chain's, or one retired over a year ago ([0284](../permapress/docs/imprint/decisions/0284-a-retired-handle-keeps-its-page-for-a-year.md)). Answers after Premium ends |
| `POST` | `/api/handles/:handle/retire` | Bearer JWT, no premium — any handle: sets `retiredAt`; it opens its page for a year and is never claimable again. No refund, and the included claim isn't given back. The webhook also retires a bought handle when its payment is fully refunded or a dispute is lost ([0284](../permapress/docs/imprint/decisions/0284-a-retired-handle-keeps-its-page-for-a-year.md), [0303](../permapress/docs/imprint/decisions/0303-a-handle-costs-ten-dollars-once.md)) |
| `GET`, `POST` | `/api/seed-gateway/*` | CORS allowlist (`SEED_GATEWAY_CORS_ORIGINS`); Node Path B proxy. The paths in its `src/routes.js`, else 404. `POST …/api/upload/arweave/batch` takes a pass from `/api/publish/passes` in `X-Seed-Publish-Authorization` while `publish-allowance` is on: 401, 402 or 429 as `/internal/uploads/reserve` says, 411 without a `Content-Length`, 413 past 101 MiB, 415 for a compressed body, 503 when Django can't be asked. Traefik limits each address to 20 requests a second (burst 100) and 100 at once: 429, with no CORS headers. A 200 for `GET /raw/{id}` may be kept by the browser for good (permapress 0355) |
| `GET` | `/api/reader-gateway/*` | `Authorization: Bearer` with `READER_GATEWAY_SECRET`, else 401. The reads of `/api/seed-gateway`, `/graphql` apart, for the Reader's servers. Traefik limits each address to 200 requests a second (burst 1000) and 300 at once (permapress 0356) |
| `GET` | `{ADMIN_URL}support/open/:id/` | Django staff session — **Open in app**: mints a one-hour support token for the pipeline's owner and redirects to the app's `/auto-publish/:id` with it in the URL fragment ([0219](../permapress/docs/imprint/decisions/0219-support-edits-auto-publish-until-the-owner-revokes.md)). 403 while the owner's Support access is off, 404 for a pipeline not on this chain, 503 while `SUPPORT_JWT_SECRET` is unset |
| `GET` | `{ADMIN_URL}support/new/:wallet/` | Django staff session — **New Auto-publish for this wallet**: the same, to the app's `/auto-publish/new`; also 403 without `canCreate` (0219) |

**Limits** (`throttles.py`, permapress 0355). Past one, the answer is 429
`{ error: "Too many requests. Try again later." }` with `Retry-After`. Each rate is an env var in
`config/settings/base.py`.

| Endpoints | Per wallet | Per address | Everyone |
| --- | --- | --- | --- |
| `/api/fetch-text` | 60/hour | 120/hour | 3000/hour, shared with the row below |
| `/api/portfolio/resolve`, `/api/portfolio/images` | 60/hour | 120/hour | as above |
| `/api/auth/payload`, `/api/auth/login` | none | 60/hour | none |
| `/api/handles/check` | 120/hour | 240/hour | none |

A new one derives from `WalletThrottle`, `AddressThrottle` or `EveryoneThrottle`, on a view that
derives from `LimitedAPIView`, which stops at the first that refuses. The address is `client_ip`'s
(`client_ip.py`): the web app's calls come from Vercel, whose function names the visitor in
`X-Permapress-Client-IP` and proves it with `WEB_PROXY_SECRET`. Where the two sides' secrets differ,
everyone on the web app counts as Vercel's one address. Never use DRF's `get_ident`.

**Support access** ([0219](../permapress/docs/imprint/decisions/0219-support-edits-auto-publish-until-the-owner-revokes.md),
[0224](../permapress/docs/imprint/decisions/0224-support-access-ships-first-for-feeds-that-are-off.md)).
Staff open an owner's pipeline from the admin (**Open in app**, `{ADMIN_URL}support/open/<id>/`),
which mints a one-hour support token (`SUPPORT_JWT_SECRET`, refused in production while unset) and
hands it to the app in the URL fragment. The list, detail, authors, test, preview, resolve and
runs endpoints accept it for an owner whose Support access is on, checked on every request along
with the staff user. Create needs `can_create`; off → on needs `can_turn_on` and the owner's active
grant. A feed that is on is read-only to support apart from authors and Turn off
(`409 support_feed_is_on`). Retry and Release also need `can_turn_on` and the owner's active grant
([0250](../permapress/docs/imprint/decisions/0250-try-again-is-turn-ons-trust.md)). Every support
write is a `FeedPipelineChange`. Grants, Check now, Cancel, delete and billing take only the owner's
JWT. `SUPPORT_ACCESS_DEFAULT_ON` turns all three
switches on for a first subscription; keep it false until the app's checkout says so. A superuser can change an
owner's switches on the `SupportAccess` admin page, with a required reason; each change is a
`SupportAccessChange` naming them ([0241](../permapress/docs/imprint/decisions/0241-a-superuser-may-turn-on-support-access-with-the-owners-agreement.md)).
Other staff see the switches read-only.

**The link back** ([0345](../permapress/docs/imprint/decisions/0345-a-feed-publishes-only-while-its-site-links-back.md),
`feed_links.py`, behind `feed-link-back`). A feed publishes only while its site links to the owner's
PermaPress page. One `FeedLink` row per chain, wallet, publication and feed keeps the last answer.
Turning on, or changing the feed or publication while on, checks inside the request, before the
baseline is read: 409 `{ error, code: "link_missing" }`, or 503 `link_unchecked` when the site or
the chain can't be read, and nothing is saved. The page the feed sits under (`own_page`)
doesn't count when the feed names several authors and none of them on every item (0351). Each item,
new or changed, checks when the last pass is over 24 hours old (`feed_links.verdict`). A new one goes
back to `detected` (`map_run`, `admit`) and a changed one waits in `checking`
(`item_updates.admit_update`). Either queues `check_feed_link` on the default queue, which reads the
site once for all that wait, of both kinds, and sends them on. No link holds the item; a site that
can't be read holds it once the last pass is 7 days old and an hour of retries has failed (0347:
the item goes on waiting, the sweep has the site read again about every 7 minutes, and
`FeedLink.unread_since` dates the outage); a chain that can't be read holds nothing,
and the task and then the sweep try again. The first hold sends one email (`feedLink`), and the
next only after a pass, whichever kind of item was held. A changed item that a Re-publish published
follows this rule too, because its new text came from the feed; the Re-publish's own runs don't.
`link_required_from` on the pipeline is when its items start to need the
link: Turn on sets it to now (null where the flag is off), and the first poll cycle after the flag is on gives feeds already on
30 days and emails their owners once. Pipelines carry
`link: { id, site, passed, requiredFrom }`, null where the flag is off.

**Owner notifications** ([0221](../permapress/docs/imprint/decisions/0221-notifications-are-settings-and-email.md),
[0223](../permapress/docs/imprint/decisions/0223-a-notification-is-turned-off-by-its-own-link.md)). Each
support write schedules `send_support_changes_email` `SUPPORT_CHANGES_EMAIL_DELAY_SECONDS` (15
minutes) out; only the send for support's newest change to that pipeline goes out, with every
change not yet emailed, so a session of edits is one email. It goes to the Stripe customer's
address, with `Reply-To: SUPPORT_INBOX_EMAIL` (none when empty), a link to its unsubscribe page
under `API_PUBLIC_URL`, and `List-Unsubscribe` / `List-Unsubscribe-Post` headers. Nothing reads
replies. A new support request (0261) sends `send_support_request_email` once, to the same address
with the same headers, under `supportRequests`. A `NotificationPreference` row, with its unsubscribe token, is made the first time a
kind is sent or set; no row means on.

JWT lives in the SPA as `permapress_billing_jwt`. Beta unlock uses `permapress_beta_jwt` and
`BETA_JWT_SECRET`. `AUTH_DOMAIN` / CORS must match the SPA origin
(`https://app.permapress.xyz` or `https://app.local.permapress.xyz:<port>`). Restricted Stripe keys
(`rk_…`), Price ids (`price_…`), never ship `sk_*` into this service if the Bun README policy
carries over.

Path B gateway: Traefik routes `/api/seed-gateway` on the API host to the
`seed-gateway-proxy` Compose service (not Django). SPA sets absolute
`VITE_SEED_GATEWAY_PROXY_BASE_URL` (`https://api.permapress.xyz/api/seed-gateway` or
`https://api.local.permapress.xyz/api/seed-gateway`). Keep `SEED_GATEWAY_HYPER_KEY` server-only;
never ship it as `VITE_*` for web. The same goes for `SEED_PUBLISH_API_KEY`, the operator's publish
key, which the proxy adds to upload requests.

## Premium / RSS rules of thumb

- **Save** persists the map with `enabled: false` (no poll/seal). **Turn on** sets `enabled:
  true` after automation enroll; each new item starts a publish run without a second confirm
  ([0118](../permapress/docs/imprint/decisions/0118-save-test-turn-on.md)).
- **Turn on publishes only what arrives while on**
  ([0149](../permapress/docs/imprint/decisions/0149-off-means-missed.md)). Off → on (and a new
  feed URL while on) stores every current `item_key` in `baseline_item_keys`, regardless of
  When; poll skips them. Items that arrive while off are missed. If the feed can't be read,
  Turn on is refused (502) and the pipeline stays off. A new publication while on, same feed URL,
  adds only the items a Re-publish of the old publication through another feed holds, so they
  aren't published again; the feed is read only when there is such a Re-publish, and one that
  can't be read refuses the save (502).
- **An item that changes in the feed publishes an update**
  ([0269](../permapress/docs/imprint/decisions/0269-an-item-that-changes-in-the-feed-publishes-an-update.md),
  `item_updates.py`), behind the `feed-item-updates` flag: where it is off, changed items are
  ignored, the `/updates` endpoints answer 404, and a new pipeline is stored as `ask`, because its
  owner was never offered the choice. Sealed runs still record their `source_item` and `head`.
  `onItemChange` on the pipeline is `publish` (new pipelines), `ask`
  (pipelines made before 0269) or `leave`; a write that omits it keeps it. Each poll reads every
  sealed run's item through the current map, normalized (markup to text, whitespace, media query
  strings), against the run's `source_item`: the item its last Publish used, or the feed's at the
  last Turn on. A map edit alone changes nothing. A difference opens a `FeedItemUpdate` (one open
  per run; the run keeps its one row per item). It settles after the env var `FEED_UPDATE_SETTLE_SECONDS`
  (1800) with no further change, then maps and either queues a `patch` of the changed properties
  on the `feed_publish` queue, once the link back allows it (above), or waits in Needs you. Holds: the body lost more than half its text,
  more than five items changed in one poll (all of them, `manyAt` shared), Ask me, and a run
  published before heads were recorded. feed-publish's `/update` adds the last: it loads the post
  from EAS and sends nothing when its attestation head differs from the run's `head` (changed in
  PermaPress) or it was unpublished. An update never sends `slug` or `publication`, and never
  empties a field: a publish automation key can't revoke, which retracting needs. Turn on records
  `source_item` for every published item in the feed and drops changes that haven't gone out, unless
  an earlier try may still land.
  A failed update isn't opened again until the item changes; its Try again asks the chain first and
  sends the same patch under the same key when a try may have gone out. That try is settled before
  the link is checked, and one the link then holds keeps its key and patch. While an update waits in
  `checking`, a change to Ask me or Leave it applies to it unless someone pressed Publish update or
  Try again (`released`). `sweep_stalled_runs` settles updates a dead worker left, as it does runs,
  and sends one left in `checking` to `admit_feed_item_update` again. A Re-publish's post is read against the item as the
  feed first shows it, and only when the feed gives the item the key the Re-publish did. An update
  makes no preserved copy yet: `/anchor` covers the run's own Publish (0264).
  Support may set Ask me or Leave it on a feed that is off; Publish an update needs `can_turn_on`
  (`403 support_updates_off`).
- **Each feed is polled in its own task.** Every 10 minutes beat's `poll_all_feed_pipelines`
  queues a `poll_feed_pipeline` per enabled feed on this chain, least recently polled first,
  spread over 90% of the interval; a task still queued at the next cycle expires. Each task
  claims its slot as Check now does, so a feed polled within `FEED_CHECK_NOW_COOLDOWN_SECONDS`,
  turned off or deleted is skipped. A feed that takes more than 90 s to read gets that as
  `last_error` and is tried again next cycle.
- **A name nobody assigned** follows `unassignedAuthor` on the pipeline (`hold` default,
  `as_identity` + `unassignedAuthorRef` / `unassignedAuthorName`, `name_only`, or `as_stand_in`
  where the `stand-ins` flag is on)
  ([0184](../permapress/docs/imprint/decisions/0184-a-name-nobody-assigned-holds-its-item.md)).
  `as_stand_in` (`stand_ins.py`,
  [0251](../permapress/docs/imprint/decisions/0251-an-unknown-name-can-publish-under-a-new-stand-in.md))
  publishes a stand-in for the name before the post. Each turn on the publish queue does one
  publish, so the run mints, goes back in line at its place, and its post goes out on a later turn.
  A `StandInMint` row is saved first and names the stand-in's own nonce key
  (`stand-in:<id>:<try>`), so Try again never makes a second one. A name that looks like one on the
  list is Held, as is the sixth new name in 24 hours. With the flag off, and in a Re-publish, a
  stored `as_stand_in` holds.
  Hold writes a `held` run with `heldAuthor` before any mapping. Nothing releases a held run but
  the author: assigning a name or leaving Hold changes no run; `…/release` and Retry do
  ([0248](../permapress/docs/imprint/decisions/0248-a-held-item-publishes-when-asked-one-at-a-time.md)). Author matching lives in
  `authors.py` (`author_key`: NFC, collapsed spaces, any case), not the sidecar's exact match.
  An entry is `{ value, refs }`, refs in byline order (a stored `{ value, ref }` reads as one ref,
  [0244](../permapress/docs/imprint/decisions/0244-an-authors-entry-names-a-list-of-identities.md)).
  With `split` on the authors edge, a name with no entry of its own is looked up part by part, and
  a held run waits on its first unknown part
  ([0245](../permapress/docs/imprint/decisions/0245-split-then-lookup.md)).
- **Run test** (`POST …/pipelines/:id/test`) applies the saved map + resolve and writes a
  `Tested` run with `seedUid` null — it must not seal. A request with `testId` writes no run.
  `assessment.py` decides the answer in the order `_map_and_queue` does: the author, then the
  required fields. Change both together.
- Resolve jobs (`resolve` extract|file on mapping edges) run inside `map_run` / test after
  ordinary `applyMapping`. There is no silent thin-html extract
  ([0113](../permapress/docs/imprint/decisions/0113-feed-map-resolve-is-a-source.md)).
- Lapsed premium **stops new automatic seals**; it does not unpublish or “delete” sealed posts
  ([0085](../permapress/docs/imprint/decisions/0085-publish-unpublish.md)). While `past_due` the
  poll skips the feed and leaves it on. When the subscription has **ended** (`canceled`,
  `unpaid`, `incomplete_expired`) the Stripe webhook turns every pipeline the wallet has on, on
  this chain, off (`off_reason = premium_ended`), and the poll does the same in case the webhook
  was missed. The owner gets one `premium-ended` email naming up to five feeds, at the Stripe
  customer's address. Deleting the wallet's Stripe customer ends Premium the same way,
  unless another of its customers pays; the owner gets no email, since the address goes with the
  customer. Nothing turns back on by itself
  ([0222](../permapress/docs/imprint/decisions/0222-premium-ending-turns-auto-publish-off.md)).
- **One publish at a time per account** (`turns.py`). `publish_feed_item`, `anchor_feed_item`
  and `publish_feed_item_update` are routed to the `feed_publish` queue (`CELERY_TASK_ROUTES`), which only `celerypublishworker`
  consumes, with `-c "${PUBLISH_TURNS:-3}" --prefetch-multiplier=1`. A worker sends only while it
  holds a turn, a `PublishTurn` row, and the table enforces the limits, not the worker count: at
  most `PUBLISH_TURNS` (3) at once, one per account, `PAYER_TURNS` (2) per payer (for now the
  account itself) and one for a large post (a property bag over `LARGE_BAG_BYTES`). Never send
  from an account without a turn. `awaiting_signer` means queued (`queued_at` is its place in
  line). An update ([0269](../permapress/docs/imprint/decisions/0269-an-item-that-changes-in-the-feed-publishes-an-update.md))
  takes a turn alone (`exclusive`): feed-publish's owned address is process-wide while it sends one,
  so it waits for every open turn to end and nothing younger passes it. A message of any of these
  tasks takes a turn, whichever run it names: `turns.take` picks the
  oldest work that may start, a post queued in the last 24 hours (`run_sweep.next_queued`), an
  update (`item_updates.next_update`) or a due preserved copy, so a lost message costs no post its place. With none, the message does
  nothing; a turn that ends is released and then sends messages for what may start (`turns.wake`),
  as the sweep does each minute. A turn whose worker died expires when its run counts as stranded
  (`run_claims.run_window`), so a restart in the middle of three publishes stops new ones for
  about seven minutes. Taking the turn claims the run as `publishing`, and stamps
  `publishing_at`, with a conditional update, so a run cancelled while queued is skipped.
  `map_run` claims a `detected` run as `mapped`, which means a worker is mapping it, and stamps
  `queued_at`. Every status a worker writes after that goes through its `Claim` (`run_claims.py`),
  which writes nothing once the run has moved on; never save a run's status past it. A seal is
  recorded whatever the claim says. A request sends `map_feed_item` through
  `services.queue_mapping`, after its commit: a worker that gets it sooner claims nothing. Route no
  other task to that queue.
- **Try again lands once** (Seed 0.8.1 host nonce key). Every publish of a run, the first
  included, goes out under `run:<id>:<publish_try>`, from a ManagedAccount wallet that pins its
  nonce, so of all its tries one UserOp can land. `publish_claimed` saves `nonce_from_block` (from
  feed-publish `/block`) and `nonce_sender` before the first send under a key. Try again asks
  feed-publish `/lookup` what landed, in `map_run` before mapping: nothing → publish under the
  same key; a seal → `sealed` with its Seed uid; a landed revert → `publish_try + 1`, new key, new
  block. A timeout or an unknown outcome never raises the try. `/publish` answers a spent key the
  same way. A feed item sent under its key stays with the publication it was sent to, Try again
  included, when the feed's publication changes after; a landed revert frees it for the feed's
  current one. A landing Django can't match (several Posts, or none) sets `needs_check`, and Try again
  is refused until a person edits the run in the admin. A publish whose worker died is asked about
  the same way without Try again (below).
- **A run whose worker died is settled by the sweep** (`run_sweep.py`; beat runs
  `sweep_stalled_runs` every minute, `setup_run_sweep_schedule`). A run is stranded once it hasn't
  moved for the publish timeout plus 120 s (`run_claims.stranded`; Delete uses the same window).
  The sweep never publishes. A `detected` run, which no worker started, is mapped again for up to
  24 hours, while its feed is on or its Re-publish is running or done; otherwise it fails. A
  `mapped` run fails, and only Try again starts it over. For a `publishing` run the sweep queues
  `settle_publishing_run`, on the default queue, which takes the run's claim and asks feed-publish
  `/lookup` what landed: a seal → `sealed`, whatever the feed or Premium say now; anything else →
  `failed`, with `publish_try` raised only by a landed revert; no block saved → nothing was sent, and
  the chain isn't asked. An `awaiting_signer` run past the window with its feed off, its Re-publish
  not running or done, or after 24 hours, goes to `held`; then the sweep sends a message for each
  piece of work that may start. The sweep never clears `property_bag`,
  `nonce_from_block` or `nonce_sender`, which say where an earlier try went.
- **Each seal gets a preserved copy** ([0264](../permapress/docs/imprint/decisions/0264-a-preserved-copy-sits-beside-the-record.md)),
  behind the `preserved-copy` flag; runs sealed before it shipped get none. Where `_apply_landed` sets
  `sealed`, `anchors.mark_pending` sets `anchor_status = pending` and queues one `anchor_feed_item`;
  beat's `sweep_anchors` (every 5 minutes, `setup_anchor_schedule`) queues a message for each pending
  run that is due. A try takes a turn, as a publish does, so a copy waits while its account
  publishes. It claims the run with a conditional update and calls feed-publish `/anchor`, which bags the
  Publish found under the run's nonce key, with every attestation the ManagedAccount made in that
  transaction as `expectedAttestations` and `asOf` the latest of their indexer `timeCreated` (Seed's
  clock for "as of"; the block's time is seconds earlier and finds no Version), and calls Seed's
  `anchorArchive`. A lookup right after the seal can miss the UserOp (Seed 0.8.2 reads logs up to a
  cached head block), so `none` and `needs_check` answer `retry`. `retry` backs
  off 1, 2, 5, 15, 60 minutes, then hourly, and becomes `gave_up` after 24 tries; a timeout, a 5xx or
  an interrupted anchor waits at least 5 minutes, so a sent anchor is indexed before the next try
  (a duplicate anchor is accepted, SDK ADR 0029). An inactive grant waits; `no_publish`,
  `unpublished`, `schema_missing`, `attester_changed` and `key_gone` (the grant's KMS key was
  disabled) stop. An anchor never changes a run's
  `status` or pauses a feed. Admin's *Try the preserved copy again* action requeues stopped and
  given-up anchors.
- **Re-publish** (archive migration, behind `archive-migration`) reads an author's back catalogue
  from the site they publish on and publishes the posts they approve through one pipeline. Its scope is
  the address's host and path, and no candidate outside it is kept. Outside it, discovery reads
  only the host's sitemaps and the pipeline's feed, and the link-back check only the PermaPress
  pages the site links to. The link-back check proves the site is theirs: a link from the site to
  their PermaPress page, or the phrase, on the home page, an about page or a recent post.
  Comment threads, recent-comment widgets and `rel=ugc` links don't count. Discovery then reads, in order, Substack's archive JSON,
  the sitemaps, the feed's pages and a crawl of at most `MIGRATION_MAX_CRAWL_PAGES` pages,
  keeping at most `MIGRATION_MAX_CANDIDATES` candidates by canonical URL; the author can add
  listing pages and post URLs. Inspect reads each candidate's page through feed-ingest `/inspect`
  and sets its access and its excluded reason (paywalled, access unknown, duplicate, not a post,
  outside When, unreadable; a page that redirects off the site is unreadable). Every read goes through feed-ingest as `PermaPressArchive/1`, obeys robots.txt,
  waits `MIGRATION_HOST_DELAY_MS` between requests to one host, and backs off on 429 and 5xx.
  Discovery and Inspect run as Celery tasks, acked late, that stop at 45 s and re-queue with a
  cursor. Discovery fails the Re-publish after 10 runs in a row end without progress (busy host,
  a step past the time limit, an error); Inspect gives a candidate three tries, and fails the
  Re-publish after a pass errors 5 times in a row outside any one candidate.

  The author chooses posts (all, a date range, or by hand), tests one with the map, and signs the
  batch with their wallet (`MigrationApproval`, at most `MIGRATION_MAX_APPROVED` per Re-publish and
  `MIGRATION_MAX_APPROVED_PER_WALLET` per wallet in 30 days). Nothing publishes without an approval
  that names the post. Beat's `feed-migration-queue` (every 30 s, `setup_migration_queue_schedule`)
  starts one approved post at a time, taking Re-publishes in turn (the one that started a post
  least recently first), only while no feed's post waits in the publish queue and no Re-publish
  post is on its way, and only for a wallet with Premium and an active key; it pauses the
  Re-publish otherwise. A post starts as a run on the pipeline whose map reads its page through
  feed-ingest `/extract` (`archive`) and then publishes like any feed item. When the map leaves
  `importUrl` empty, the run sets it to the post's address, so the post cites its original page and
  a title whose `canonicalHome` is `source` points search engines there. A run that fails on an
  unexpected error says a sentence, never the exception's text. A Re-publish stays running while any
  of its runs is on its way; the sweep settles one a dead worker left. A post that a run of
  Auto-publish or another Re-publish holds for the publication (sealed, on its way, or held or
  failed and still open to Try again) is skipped as a duplicate; a run that will never seal
  (skipped, or held or failed in a cancelled Re-publish) gives the post up to the next one, unless
  it has a saved block or `needs_check`: what it sent may still land, so it keeps its post until a
  landed revert clears the block. The same feed's next Re-publish may take such a run over, because
  it goes on under the same nonce key and asks the chain first, but not one with `needs_check`. The
  poll skips a feed item whose link or guid a Re-publish of that publication, or on that pipeline,
  holds. Every post of a Re-publish publishes to the publication the Re-publish was signed for
  (`Migration.publication_seed_uid`), Try again included, even once the feed has another. Duplicate
  matching goes by the publication each run went to or would go to (`run_publication`), so a new
  Re-publish to the feed's new publication may publish posts the old one has, each as its own run. A
  Re-publish post caught by Premium lapsing fails rather than being skipped, so Try again
  publishes it once Premium is back. A map change
  pauses running Re-publishes on the pipeline; Premium ending pauses them and names them in its
  email. A Re-publish that finishes, or pauses because its key isn't active, emails the owner under
  the `republish` notification. Staff try it on the fixture sites with
  `manage.py migration_dry_run <url> --wait`, which reads only `FEED_INGEST_ALLOW_HOSTS`, skips the
  link-back and prints counts by source, state and reason; `--approve N|all` approves and tests
  posts without sealing, `--map` writes a map to its own pipeline and `--truth` prints the report.
  `manage.py migration_report <id> [--truth PATH]` scores a Re-publish against a fixture's truth
  and totals bytes and gas per sealed post.
- Publication claim lookup for the public tier is fail-open
  ([0055](../permapress/docs/imprint/decisions/0055-claim-fails-open.md)): unknown → default
  (non-premium) theme.
- Theme overlay ([0057](../permapress/docs/imprint/decisions/0057-premium-restyles-this-page.md))
  is deferred; do not build it ahead of the feed map.

Client Imprint UI rules (seal blue, `--press`, etc.) apply to the SPA/site, not this API. Read
`../permapress/AGENTS.md` and `docs/imprint/` when a change touches client-facing copy or
entitlement UX.

## Branches: `staging` is where work lands; `main` is production

[`../permapress/docs/imprint/decisions/0172-main-is-production.md`](../permapress/docs/imprint/decisions/0172-main-is-production.md)
applies here as in `permapress`.

- **Base work on `staging` and merge into `staging`.** Feature branches and worktrees branch from
  `staging` and merge back into it. `origin/staging` is what the staging environment
  (`api.staging.permapress.xyz`) runs.
- **`main` is the commit production runs. Never commit, merge or push to it.** Promotion moves it,
  by fast-forward only, to a commit already on `staging` and tested there, and only after
  production runs it. A person runs `scripts/promote [<sha>]`
  ([0187](../permapress/docs/imprint/decisions/0187-promote-runs-off-github.md)): it checks the
  commit (on `staging`, CI passed, deployed to staging) and 0171's Seed gate through
  `../permapress/scripts/release-gate`, asks for `y`, runs
  the production deploy for that commit, then `git push <remote> <sha>:refs/heads/main`
  (no `--force`), where `<remote>` is the clone's remote for this repository, whatever its name
  ([0324](../permapress/docs/imprint/decisions/0324-promote-uses-the-clones-remote-for-this-repository.md)). With `--wait` it asks for `y` first, then waits for CI, a staging deploy that
  is already running and a parked gate before deploying. Agents may run `scripts/promote --check`, which stops before approval. Every
  deploy is one exact commit (`$BOUNDARY_DEPLOY_SHA` on the box), recorded as a GitHub
  Deployment.
- **Deploys are hands-off.** Nothing a feature needs may depend on someone running a command on
  the box. Schema and data changes go in a migration. Setup that is not a migration (a beat
  `PeriodicTask`, say) goes in an idempotent management command listed in `SETUP_COMMANDS` in
  `permapress_api/users/management/commands/deploy_setup.py`, in the same change that needs it.
  `scripts/update.sh` and the boot script run `deploy_setup` after `migrate` on every deploy and
  promote. A one-off command that is destructive or needs a backup first (like
  `drop_legacy_feeds_app`) does not go there; raise it with the user instead. A new variable a
  service needs in `.envs/.production/.django` goes in `scripts/required-django-env` in the same
  change (`.postgres` has `scripts/required-postgres-env`): both scripts check those lists before
  `compose up` and stop the deploy if a synced file lacks one. That includes a variable whose
  default lets the service start but breaks a feature, such as a Stripe key; the list's header
  says which variables are left out and why. Changing an env value needs no restart step, because `compose up -d` recreates every
  container whose environment changed.
- **Migrations only add; removals wait for a later release.** `scripts/update.sh` migrates before
  it replaces the app containers
  ([0171](../permapress/docs/imprint/decisions/0171-a-deploy-waits-for-what-it-needs.md)), so the
  old code serves on the new schema until the swap, and for longer when a deploy stops in between.
  A new column on an existing table needs `null=True` or a `db_default`: Django drops a plain
  `default` from the column after adding it, and the old code's inserts then fail. Drop or rename
  a column or table only once the code running in production no longer uses it. A failed
  migration stops the deploy with the old containers still serving.
- **`main` is always an ancestor of `staging`.** Don't merge `main` into `staging`, except the
  back-merge after a hotfix (`hotfix/*` from `main`, tested on staging, promoted).
- **Rollback** is a revert on `staging` (or a hotfix), promoted like anything else. `main` never
  moves backwards.
- Both environments attest on OP Sepolia and keep their own Postgres, Redis and secrets
  (`.envs/.staging/`). Auto-publish grants are per environment.
- **Work testers should see but production shouldn't can land on `staging` dark**, behind an entry
  in the root `features.json`
  ([0291](../permapress/docs/imprint/decisions/0291-a-feature-can-ship-dark-per-environment.md)).
  To add one, add `"name": { "on": ["development", "staging"], "decision": "NNNN" }` and check
  `feature_on("name")` from `permapress_api.features`: list the feature's capability in
  `capabilities()` only where it is on, and have its views answer 404 elsewhere. A feature the web
  shows uses the same name in `../permapress/features.json`, with the capability in its `api`. To
  ship it, add `production` to `on` and promote. To remove it, in the next change after it ships,
  delete the entry and its `feature_on` calls in both repos. The environment is `PERMAPRESS_ENV`,
  which the deploy passes to `scripts/update.sh`; unset
  is `development` under `DEBUG`, otherwise `production`, and `/health` reports it as `environment`.
  A flag doesn't hold back a migration or a change to an existing endpoint.
- **A flag can be on for testers only**
  ([0305](../permapress/docs/imprint/decisions/0305-a-flag-can-be-on-for-testers-only.md)). Its
  optional `testers` list names environments, never also in `on`, where it is on only for wallets
  staff tick it for under **Testers** in Django Admin. There, `feature_on("name", wallet)` is true
  only for such a wallet (lowercase, the JWT's `sub`) and `feature_on("name")` is false;
  `feature_served("name")` is true in either list and gates `capabilities()` and views anyone may
  call. A view behind a tester-only flag answers 404 where it isn't served, 401 without a valid
  token, then 404 for a wallet that isn't a tester. `GET /api/auth/features` gives the web the
  caller's tester flags. The web's entry carries the same `testers` list. Opening the feature to
  everyone is moving the environment from `testers` to `on`.
- **Install the hooks once per clone:** `git config core.hooksPath .githooks` (it also runs
  pre-commit). `pre-push` refuses any update to `main` unless `scripts/promote` is making it. Agents
  get the same rule from `.claude/hooks/guard-main.sh`, which also keeps them from running
  `scripts/promote`: a person starting it is the production approval.
- **`main` is watched.** `.github/workflows/main-guard.yml` checks every push to `main` against
  promote's rules and opens a `main-guard` issue for one that breaks them
  ([0190](../permapress/docs/imprint/decisions/0190-main-is-watched-by-a-workflow.md)).
  `scripts/main-guard` is the same file as in `../permapress`; change both.

## Issues: tracked in permapress, on board 4

Work here is tracked as issues in `JournoLabs/permapress` on
[board 4](https://github.com/orgs/JournoLabs/projects/4). Every commit names its issue in full
(`Refs JournoLabs/permapress#N`, `Completes JournoLabs/permapress#N`; a bare `#N` is an issue in
this repo) or says `Refs: none`. `.githooks/commit-msg` checks it through
`scripts/check-commit-message.mjs`, a copy of the one in permapress: change both. Statuses, flags
and the reconcile script are in
[`docs/issue-tracking.md`](../permapress/docs/issue-tracking.md) in permapress.

## Conventions

- Prefer **Docker + just** (`just up`, `just manage`, `just pytest`) for the full stack.
  Local edge is Traefik (`api` / `flower` / `traefik` / `fixtures.local.permapress.xyz`); run
  `sudo ./add_local_hosts.sh` once and install [mkcert](https://github.com/FiloSottile/mkcert)
  (`just up` writes `.local-ssl/` for trusted HTTPS). Ops UIs use Django **staff** ForwardAuth,
  not wallet JWT.
- New apps: `permapress_api/<name>/`, add to `LOCAL_APPS`, include its `urls.py` from `config/urls.py`
  with full paths and no trailing slash (`api/<name>/…`).
- Every `/api/` view derives from the base that says who may call it: `WalletAPIView`
  (`billing/auth.py`, the owner's billing JWT; read `self.wallet`), `OwnerOrSupportAPIView`
  (`auto_publish/auth.py`, that or a support token; read `self.actor`, and list the methods
  support is refused in `owner_only_methods`) or `PublicAPIView`. The first two run `sign_in`
  before the handler, after throttles. A check that comes before or straight after the token, such
  as a feature flag's 404, goes in an override of `sign_in` that raises `RefusedError`. Premium
  and ownership stay in the handler. `tests/test_api_view_bases.py` fails on a view with no base,
  and lists the public views and the few with their own check, each with its reason.
- `tests/sign_in_contract/` records what every `/api/` route answers to each kind of token, since
  the SPA depends on the exact bodies. After adding a route or a deliberate change, record it again as
  `tests/test_sign_in_contract.py` says, and read the diff.
- The Node sidecars' HTTP helpers are `src/http-util.js`, the same file in each because each image
  builds from its own folder. After editing one, run `scripts/check-http-util --fix <service>`.
- Match surrounding Django/DRF idiom; prefer editing an existing module over adding layers.
- Test Auto-publish locally with `services/feed-fixture` (on by default in `just up`; `just feed-item`,
  `just feeds-poll`); see its README.
- Long work → **Celery** tasks (and beat for polling), not request-thread loops.
- Python 3.14, **uv**, **Ruff**, **mypy**, **pytest** (`--ds=config.settings.test`).
- Tests run on SQLite, which has no advisory locks. A test that needs one is skipped there; add it to
  `LOCK_TESTS` in `scripts/test-postgres` (`just test-postgres`), which CI runs too.
- Tests can't reach the network. The root `conftest.py` blocks any host that isn't loopback or in
  `tests/network_allowlist.json` (each entry needs a reason), and fails the test even if the code
  catches the error. Mock the client instead. Postgres connects through libpq and isn't affected.
- Secrets and `.envs/` stay out of git. Never commit Stripe live keys or JWT secrets.
