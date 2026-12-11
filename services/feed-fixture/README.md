# feed-fixture

An RSS feed for testing Auto-publish end to end. No dependencies.

| | Where | Started by |
| --- | --- | --- |
| Local | `https://fixtures.local.permapress.xyz` | `just up` (Compose profile `fixtures`; `--no-fixtures` skips it) |
| Production | `https://fixtures.permapress.xyz` | Always on in `docker-compose.production.yml` |

Once, locally: `sudo ./add_local_hosts.sh` (adds `fixtures.local.permapress.xyz`).

```bash
just up                      # stack + fixture; control page at https://fixtures.local.permapress.xyz
just feed-item demo           # add a complete item to the `demo` feed
just feeds-poll               # poll every pipeline that is on, now
just feeds-runs 12            # watch pipeline 12's runs
```

Feed URL for the app: **`https://fixtures.local.permapress.xyz/feeds/demo.xml`** (production:
`https://fixtures.permapress.xyz/feeds/demo.xml`). The same URL works everywhere it's read:

- **Browser** (image previews, links): `/etc/hosts` → Traefik, mkcert cert. Production: DNS,
  Let's Encrypt.
- **Django, Celery, feed-ingest:** Traefik's network alias for the fixture host, in both stacks.
  Locally they trust mkcert through `.local-ssl/ca-bundle.pem` (`SSL_CERT_FILE`) and
  `.local-ssl/rootCA.pem` (`NODE_EXTRA_CA_CERTS`), written by `scripts/ensure_local_ssl.sh`.

`http://localhost:1988` is a plain, unauthenticated fallback locally. Any feed name works:
`/feeds/{name}.xml` is created on first read, except in production (below). Give each pipeline
under test its own feed.

## Who can reach what

Both stacks route the fixture the same way, with two Traefik routers on one service:

- **Open:** `GET`/`HEAD` on `/feeds/{name}.xml`, `/feeds/{name}/articles/{id}`,
  `/feeds/{name}/media/{id}.png` and `/health`. Django, Celery and feed-ingest fetch these with
  no session, so they can't sit behind auth.
- **`admin-auth`** (staff session, same as Flower and the Traefik dashboard): everything else,
  i.e. the control page, `GET /feeds/{name}` and every `POST`/`PATCH`. Log in at
  `api.permapress.xyz/admin/` (locally `local.api…`) and the session cookie carries over.

In production `FEED_FIXTURE_AUTOCREATE=false`, so an open read of a feed that doesn't exist is a
404 rather than a new feed. Create one from the control page (or `POST /feeds/{name}/reset`).

In production the CLI runs over SSH:
`docker-compose -f docker-compose.production.yml exec feed-fixture node src/cli.js item demo`.

Every new feed starts with **three items**, so Turn on always has items it must not seal
([0149](../../../permapress/docs/imprint/decisions/0149-off-means-missed.md)). State is kept
in a volume, so guids survive a restart. `reset` makes new guids.

## Presets

| Preset | Item |
| --- | --- |
| `complete` (default) | title, link, guid, pubDate, `dc:creator`, category `news`, description, `content:encoded` |
| `no-body` | no `content:encoded`: held unless html comes from the link |
| `image` | `complete` plus a PNG `enclosure` |
| `link-only` | title, link, guid only; the body lives at the link |
| `no-guid` | no guid, so `item_key` falls back to the link |

Override any of `title category author description html guid pubDate` as `key=value`:
`just feed-item demo no-body category=sports`. Over HTTP, `authors` also takes a list of names or
`{ name, email?, uri? }` objects.

## Authors

Without settings, every item is by `Fixture Author`. On the control page (or
`POST /feeds/{name}/authors`), give a feed a pool of up to 50 mock authors and deal them out:

| Setting | Values |
| --- | --- |
| `count` | Pool size, 0–50. `0` means no item has an author |
| `perItem` | `one` (default): one author from the pool. `many`: 2 to `maxPerItem` different authors |
| `maxPerItem` | Default 3; at least 2. Capped by the pool size |
| `byline` | `repeat` (default): one `dc:creator` / Atom `<author>` per author. `joined`: one element with every name, "A, B and C" |

Mock authors are fixed by position: author 1 of every pool has the same name, `example.com`
email and `https://example.com/authors/…` uri, so a pool keeps its people across resets and
restarts. Atom writes the email and uri; RSS writes the name only. The article page links each
name with `rel="author"`.

Saving the settings deals new authors to every item in place, with the same guids. If a
pipeline has already read the feed, reset it afterwards. Reset keeps the settings, and new
items are dealt from the pool. `link-only` items have no author. `{}` goes back to
`Fixture Author`.

## Recipes

| Recipe | Does |
| --- | --- |
| `just feed-item [feed] [preset] [key=value …]` | Add an item |
| `just feed-edit feed id key=value …` | Change an item in place (same guid) |
| `just feed-fail [feed] [500\|timeout\|garbage\|off]` | Make the feed fail until `off` |
| `just feed-reset [feed]` | Three items, new guids |
| `just feed-show [feed]` | List items |
| `just feeds-poll [pipeline id]` | `poll_pipeline` now; map and publish still go through Celery |
| `just feeds-runs id` | Pipeline state and runs, re-printed on change |

`timeout` waits 40s, longer than the 30s fetch timeout in Django.

## HTTP

| Method | Path | Does |
| --- | --- | --- |
| `GET` | `/` | Control page (admin) |
| `GET` | `/feeds/{name}.xml` | RSS 2.0, newest first; `?format=atom` for Atom |
| `GET` | `/feeds/{name}` | State as JSON (admin) |
| `POST` | `/feeds/{name}/items` | `{ preset?, …overrides }` → the new item |
| `PATCH` | `/feeds/{name}/items/{id}` | Change an item in place |
| `POST` | `/feeds/{name}/fail` | `{ status }`, `{ timeoutMs }` or `{ body }`; `{}` clears |
| `POST` | `/feeds/{name}/authors` | `{ count, perItem?, maxPerItem?, byline? }`; `{}` clears |
| `POST` | `/feeds/{name}/reset` | Three items, new guids |
| `GET` | `/feeds/{name}/articles/{id}` | The item as a full page, for *Extract the page from link* |
| `GET` | `/feeds/{name}/media/{id}.png` | A flat-colour PNG; hues skip the seal and press bands. Answers `HEAD` |

## Why the guards let it through

`fetch_feed_xml` has no host check, and feed-ingest's `assertSafeHttpUrl` checks the
hostname string only, so the fixture host passes both. Both are production gaps. Note that
inside either stack the fixture host resolves to Traefik's private address (the network alias),
so a guard that checks resolved IPs will block it. When they close, allow the fixture host
explicitly with a setting rather than leaving them open.

## Tests

```bash
cd services/feed-fixture && node --test test/*.test.js
```
