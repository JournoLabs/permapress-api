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

## Sites

Generated websites for archive migration (permapress's archive migration design), one per host.
Each is shaped like the platform it names, and `/_truth.json` lists every post it holds, so
discovery, Inspect and extraction can be scored against a known answer.

| Profile | Local host | Post URL | Discovery routes |
| --- | --- | --- | --- |
| `ghost` | `ghost.fixtures.local.permapress.xyz` | `/{slug}/` | `/sitemap.xml` → `/sitemap-posts.xml`; `/rss/` (newest 15) |
| `substack` | `substack.fixtures.local.permapress.xyz` | `/p/{slug}` | `/api/v1/archive?sort=new&offset=N&limit=M` (at most 50); `/sitemap.xml`; `/feed` (newest 20) |
| `wordpress` | `wordpress.fixtures.local.permapress.xyz` | `/{yyyy}/{mm}/{slug}/` | `/wp-json/wp/v2/posts?page=N&per_page=M` (`X-WP-Total`, `X-WP-TotalPages`; named by `<link rel="https://api.w.org/">`); `/wp-sitemap.xml` → `/wp-sitemap-posts-post-N.xml` (100 each); `/feed/?paged=N` (10 each) |
| `plain` | `plain.fixtures.local.permapress.xyz` | `/posts/{slug}.html` | `/` and `/page/N/` (10 links each); `/feed.xml` (newest 10); no sitemap |

The production stack serves the same profiles at `{profile}.fixtures.{domain}`. Every site has
`/robots.txt`, an about page linked from its home page, a generator sign and its platform's paywall
markup (plain has none: a paywalled post there is only cut short).

A site is a config: `posts` (1 to 2,000, default 40), `seed` (default 1), `authors` (default 3),
`defects` and `linkBack`. Posts, dates (about five years, newest first), bodies and where each
defect lands all follow from it, so the same config is always the same site. Changing one defect
doesn't move the others.

| Defect | Value | Effect |
| --- | --- | --- |
| `paywalled` | fraction | the post serves 2 paragraphs and the paywall marker |
| `missingFromSitemap` | fraction | left out of sitemaps and the Substack archive; still on listing pages |
| `noDate` | count | no `datePublished` anywhere on the page |
| `redirects` | count | `/old/{slug}` answers 301 to the post |
| `duplicateCanonical` | count | a copy at `{slug}-copy` whose canonical names the original |
| `notAPost` | count | a page that looks like a post but has `og:type` `website` |
| `brokenImages`, `hugeImages` | count | an image that is 404, or over 5 MB |
| `slowMs` | ms | every response waits this long |
| `rateLimitEvery` | n | every nth request answers 429 with `Retry-After: 1` |
| `robotsDisallow` | path | a `Disallow:` line in `robots.txt` |

`linkBack` is `{ url?, phrase?, on }` with `on` one of `about`, `footer` or `post` (the newest
public post): the page carries `<a href="{url}">` and the phrase.

```bash
just fixture-site substack posts=120 paywalled=0.1 noDate=3
just fixture-site ghost linkBack=https://app.local.permapress.xyz/@ada
just fixture-site wordpress reset
```

The CLI sets `linkBack` on the about page; for `footer`, `post` or a phrase, `POST` the config to
`/_control/site`. Staff routes on each site host, behind `admin-auth` like the control page:
`GET /_truth.json`, `POST /_control/site` (a partial config, merged; defects key by key) and
`POST /_control/reset`. Truth gives each post its `url`, `canonicalUrl`, `aliases` (redirects and
copies), `title`, `datePublished`, `authors`, `access`, `kind`, `inSitemap`, `words`, `text` and
`images`. A config is kept in the state volume; a host never set serves the defaults.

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
