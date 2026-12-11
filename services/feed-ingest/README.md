# feed-ingest

Internal Node sidecar for PermaPress RSS pipelines. Django/Celery call it on the
Docker network (`http://feed-ingest:1986`). **Not** exposed via Traefik.

## Endpoints

| Method | Path | Body | Response |
| --- | --- | --- | --- |
| `GET` | `/health` | — | `{ ok: true }` |
| `POST` | `/parse` | `{ xml }` | `{ items: Record[] }` (enclosure / media:* flattened) |
| `POST` | `/sources` | `{ xml }` | flattened items → `rssItemToSources` |
| `POST` | `/apply` | `{ rawItem, mappingDocument, targets }` | `{ propertyBag }` (skips `resolve:*` mappings) |
| `POST` | `/archive` | `{ head, body }` | `{ html }`: the 0174 h-entry archive (see below) |
| `POST` | `/extract` | `{ url, allowEmpty? }` | `{ html, finalUrl, title?, summary?, featureImageUrl?, siteName?, datePublished?, ogType?, jsonLdTypes?, icons?, manifestUrl? }` |
| `POST` | `/page-images` | `{ url }` | `{ finalUrl, images: [{ url, source, width?, height?, sizes? }], manifestUrl? }`: every image the page names, for the clip image picker (permapress 0266) |
| `POST` | `/classify` | `{ url }` | `{ class, contentType, finalUrl, error? }` |
| `POST` | `/fetch-file` | `{ url }` | `{ contentType, finalUrl, base64, byteLength }` |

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
public pages strip when typesetting (0093). SPA shells with only a meta/og dek fail
with 422 (no fake `<p>` from description); JSON-LD `articleBody` is allowed when present.
Used when a pipeline mapping is `resolve:{rssSourceId}:extract` (0113) — not for silent
thin-html fill.

`ogType`, `jsonLdTypes` (every JSON-LD `@type` on the page), `icons` (apple-touch-icons with their
declared `sizes`) and `manifestUrl` are for the portfolio resolve, which uses them to tell a Site
from an Article and to pick a Site's icon (permapress 0210).

### `/classify` + `/fetch-file`

HEAD / Range probe for MIME class (`html` / `image` / `audio` / `video`), and byte
fetch for file resolve jobs / sample media proxy.

### Outbound fetches

`/extract`, `/page-images`, `/classify` and `/fetch-file` connect only to public addresses. `src/ssrf.js` resolves
the host, refuses it if any address it resolves to is loopback, private, link-local, CGNAT,
reserved or multicast (an IPv4-mapped IPv6 address is judged as its IPv4 address), and opens the
socket to the checked address. Every redirect hop connects the same way. Bodies stream and stop
at the size limit. `FEED_INGEST_ALLOW_HOSTS` lists hostnames exempt from the address check; both
stacks set it to the feed fixture, which resolves to Traefik's container address.

Uses `@seedprotocol/mapping` from npm (headless entry — React is not required).
