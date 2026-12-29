# feed-ingest

Internal Node sidecar for PermaPress RSS pipelines. Django/Celery call it on the
Docker network (`http://feed-ingest:1986`). **Not** exposed via Traefik.

## Endpoints

| Method | Path | Body | Response |
| --- | --- | --- | --- |
| `GET` | `/health` | — | `{ ok: true }` |
| `POST` | `/parse` | `{ xml, site? }` | `{ items: Record[] }` (enclosure / media:* flattened). With `site: true`, also `site: { link, authors, credits }`: the site's address the feed gives (null when it gives none), every name its items credit, and the names each item credits. 422 when `xml` isn't a feed |
| `POST` | `/sources` | `{ xml }` | flattened items → `rssItemToSources`. 422 as `/parse` |
| `POST` | `/apply` | `{ rawItem, mappingDocument, targets }` | `{ propertyBag }` (skips `resolve:*` mappings) |
| `POST` | `/archive` | `{ head, body }` | `{ html }`: the 0174 h-entry archive (see below) |
| `POST` | `/extract` | `{ url, allowEmpty?, archive? }` | `{ html, finalUrl, title?, summary?, featureImageUrl?, siteName?, datePublished?, ogType?, jsonLdTypes?, icons?, manifestUrl? }` |
| `POST` | `/page-images` | `{ url }` | `{ finalUrl, images: [{ url, source, width?, height?, sizes? }], manifestUrl? }`: every image the page names, for the clip image picker (permapress 0266) |
| `POST` | `/classify` | `{ url }` | `{ class, contentType, finalUrl, error? }` |
| `POST` | `/fetch-feed` | `{ url }` | `{ xml, finalUrl }`: an owner's RSS or Atom feed (see below) |
| `POST` | `/fetch-file` | `{ url, maxBytes? }` | `{ contentType, finalUrl, base64?, byteLength }`: no `base64` when the file is over `maxBytes`; a 413 when it is over 25 MiB |
| `POST` | `/fetch-text` | `{ url, accept? }` | `{ status, finalUrl, contentType, retryAfter, body }`: Re-publish's raw reads (robots.txt, sitemaps, feeds, archive JSON) |
| `POST` | `/inspect` | `{ url }` | `{ status, finalUrl, retryAfter, page }`: what a post page says about itself, for Re-publish |

A request body past 160 MiB is a 413 (`MAX_BODY_BYTES` in `src/index.js` says why).

### `/archive`

Writes the archive document an assembled `html` seals: a microformats2 h-entry with the head
blocks in a `<header>` and the body, normalized by parse5, in `e-content` (0174, 0177). `head` is
`{ title?, summary?, authors?, datePublished?, featureImage? }`; Django's `archive_input` builds it.
It runs `src/archive.generated.js`, a bundle of the SPA's `packages/imprint/src/archive.ts`.
Don't edit the bundle: change `archive.ts`, then run `bun scripts/gen-derive-assemble-parity.ts`
in `../permapress`, which also rewrites the parity fixture. `parse5` is pinned to the SPA's version.

### `/extract`

Fetches a canonical article URL, runs Mozilla Readability
(port of SPA Bring-in), and best-effort materializes remote `img[src]` to data URLs.
Does **not** strip leading title/dek/hero twins — stored `html` is archival (0119);
public pages strip when typesetting (0093).
Readability keeps only the post's text block, so a `<figure>` elsewhere in the page's one
`<article>` (a hero before the text, say) is added back before or after it as
`<figure><img></figure>`, with its `<figcaption>` when it has one. SPA shells with only a meta/og dek fail
with 422 (no fake `<p>` from description); JSON-LD `articleBody` is allowed when present.
Used when a pipeline mapping is `resolve:{rssSourceId}:extract` (0113) — not for silent
thin-html fill.

`title` and `featureImageUrl` follow `src/pageFacts.js`, as `/inspect`'s do. The title is
`og:title`, `twitter:title`, the JSON-LD headline, `<title>`, then the first `<h1>`. The image is
`og:image`, unless `og:image:width` is under 200, then `twitter:image`, then the JSON-LD image.
`datePublished` is `article:published_time`, then JSON-LD `datePublished`, then the first
`<time datetime>`; `/inspect` reads JSON-LD first, on purpose.

`ogType`, `jsonLdTypes` (every JSON-LD `@type` on the page), `icons` (apple-touch-icons with their
declared `sizes`) and `manifestUrl` are for the portfolio resolve, which uses them to tell a Site
from an Article and to pick a Site's icon (permapress 0210).

With `archive: true` (a Re-publish reading a post at its turn) the page and its images are fetched
under the `PermaPressArchive/1` user agent, which the site's robots.txt names. Django checks
robots.txt for the page's address only; image addresses, most of them on another host, aren't
checked. An upstream failure is a 502 with `upstreamStatus`, `finalUrl` and the page's
`retryAfter`, so Django keeps the host's turn as it does for `/inspect`. A redirect that leads
nowhere has its 3xx as `upstreamStatus`.

### `/classify` + `/fetch-file`

HEAD / Range probe for MIME class (`html` / `image` / `audio` / `video`), and byte
fetch for file resolve jobs / sample media proxy.

### `/fetch-feed`

Every read of an owner's feed: preview, polling, Turn on and Run test. Sent as
`PermaPressFeedBot/1.0`, and decoded by the charset in the response's `Content-Type`, or UTF-8.
Errors are a refused URL (400), a feed past 20 MB (413), a read past 25 s (504) and a 502, which
carries `upstreamStatus` when the feed's host answered with an error.

### `/fetch-text` + `/inspect`

Re-publish's reads, sent as `PermaPressArchive/1 (+https://permapress.xyz)`, the agent
`robots.txt` rules name by the token `PermaPressArchive`. Any upstream status answers 200 with
that `status` and the `Retry-After` header as `retryAfter` (or null), so Django can space and retry
requests per host; `body` is `''` and `page` is null unless the status is 2xx. Redirects are
followed, at most 8 hops, and `finalUrl` names where they ended. A redirect without `Location`,
or a chain past 8 hops, answers 200 with the last redirect's 3xx as `status`, which Django doesn't
retry.

An HTML page is decoded by the charset in the response's `Content-Type`, else by its
`<meta charset>`, else as UTF-8, here and in `/extract`. Any other text skips the `<meta>` step.

| Error | Cause | Retried by Django |
| --- | --- | --- |
| 400 | A refused URL: not http(s), or not a public address | no |
| 413 | A body past 5 MB | no |
| 502 | The host can't be reached: DNS, connection or TLS | yes |
| 504 | A read past 20 s | yes |

`page` is `{ canonicalUrl, ogType, jsonLdTypes, isPost, title, datePublished, authors,
featureImageUrl, tags, wordEstimate, statedWords, imageCount, access, accessSignal, feedUrls }`.
`datePublished` is JSON-LD `datePublished`, then `article:published_time`, then the first
`<time datetime>` inside `<article>`. `title` and `featureImageUrl` are read as `/extract` reads
them. `isPost` is true when `og:type` is `article` or a JSON-LD
type is an article type, false when either names something else, and true with neither.
`access` is `paywalled` when a Ghost, Substack or WordPress membership marker is on the page
(`accessSignal` names the selector), when a JSON-LD node says `isAccessibleForFree` is false
(`isAccessibleForFree`), or when `article:content_tier` is `locked` or `metered`
(`content-tier`). It is `unknown` when the page states a length (JSON-LD `wordCount`,
`timeRequired` or a `twitter:data*` reading time) at least three times `wordEstimate`
(`short-body`), or when the body's last block, or that of the page's own `<article>`, asks the
reader to subscribe or sign in (`subscribe-end`): at any length on a page that names no platform
(no Ghost or WordPress `generator`, no Substack assets), under 300 words otherwise. Otherwise it
is `public`. `wordEstimate` counts the words Readability reads;
`imageCount` counts the `<img>` in `<article>`, or in Readability's body without one.

### Outbound fetches

`/extract`, `/page-images`, `/classify`, `/fetch-feed`, `/fetch-file`, `/fetch-text` and `/inspect` connect only to public addresses. `src/ssrf.js` resolves
the host, refuses it if any address it resolves to is loopback, private, link-local, CGNAT,
reserved or multicast (an IPv4-mapped IPv6 address is judged as its IPv4 address), and opens the
socket to the checked address. Every redirect hop connects the same way. Bodies stream and stop
at the size limit. `FEED_INGEST_ALLOW_HOSTS` lists hostnames exempt from the address check; both
stacks set it to the feed fixture, which resolves to Traefik's container address. Django gets the
same list, and `manage.py migration_dry_run` reads only those hosts.

Uses `@seedprotocol/mapping` from npm (headless entry — React is not required).
