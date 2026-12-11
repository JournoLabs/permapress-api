/**
 * RSS 2.0, Atom, article pages and media for the fixture feed.
 */
import { deflateSync } from 'node:zlib'
import { authorsOf } from './store.js'

export function escapeXml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
}

function cdata(value) {
  return `<![CDATA[${String(value).replaceAll(']]>', ']]]]><![CDATA[>')}]]>`
}

export function articleUrl(baseUrl, feedName, id) {
  return `${baseUrl}/feeds/${feedName}/articles/${id}`
}

export function mediaUrl(baseUrl, feedName, id) {
  return `${baseUrl}/feeds/${feedName}/media/${id}.png`
}

export function feedUrl(baseUrl, feedName) {
  return `${baseUrl}/feeds/${feedName}.xml`
}

/** "A", "A and B", "A, B and C". */
export function joinNames(authors) {
  const names = authors.map((a) => a.name)
  return names.length < 3 ? names.join(' and ') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

/**
 * How the feed writes a byline: `repeat` gives each author an element of their own, `joined`
 * puts every name in one element ("A, B and C"), as many hosts do.
 */
function bylineAuthors(feed, item) {
  const authors = authorsOf(item)
  if (feed.authorship?.byline === 'joined' && authors.length > 1) return [{ name: joinNames(authors) }]
  return authors
}

function atomAuthor(author) {
  const parts = [
    `<name>${escapeXml(author.name)}</name>`,
    author.email ? `<email>${escapeXml(author.email)}</email>` : null,
    author.uri ? `<uri>${escapeXml(author.uri)}</uri>` : null,
  ].filter(Boolean)
  return `<author>${parts.join('')}</author>`
}

export function renderRss(feed, baseUrl) {
  const items = feed.items.map((item) => {
    const link = articleUrl(baseUrl, feed.name, item.id)
    const lines = [
      `<title>${escapeXml(item.title)}</title>`,
      `<link>${escapeXml(link)}</link>`,
      item.guid ? `<guid isPermaLink="false">${escapeXml(item.guid)}</guid>` : null,
      `<pubDate>${new Date(item.pubDate).toUTCString()}</pubDate>`,
      ...bylineAuthors(feed, item).map((a) => `<dc:creator>${escapeXml(a.name)}</dc:creator>`),
      item.category ? `<category>${escapeXml(item.category)}</category>` : null,
      item.description ? `<description>${escapeXml(item.description)}</description>` : null,
      item.html ? `<content:encoded>${cdata(item.html)}</content:encoded>` : null,
      item.enclosure
        ? `<enclosure url="${escapeXml(mediaUrl(baseUrl, feed.name, item.id))}" type="image/png" length="${pngFor(item.id).length}"/>`
        : null,
    ].filter(Boolean)
    return `    <item>\n      ${lines.join('\n      ')}\n    </item>`
  })
  return `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Fixture: ${escapeXml(feed.name)}</title>
    <link>${escapeXml(feedUrl(baseUrl, feed.name))}</link>
    <description>Local feed for testing Auto-publish.</description>
${items.join('\n')}
  </channel>
</rss>
`
}

export function renderAtom(feed, baseUrl) {
  const updated = feed.items[0]?.pubDate ?? new Date(0).toISOString()
  const entries = feed.items.map((item) => {
    const link = articleUrl(baseUrl, feed.name, item.id)
    const lines = [
      `<title>${escapeXml(item.title)}</title>`,
      `<link href="${escapeXml(link)}"/>`,
      // Atom requires an id; with no guid the link stands in, as item_key_for does.
      `<id>${escapeXml(item.guid ?? link)}</id>`,
      `<updated>${item.editedAt ?? item.pubDate}</updated>`,
      `<published>${item.pubDate}</published>`,
      ...bylineAuthors(feed, item).map(atomAuthor),
      item.category ? `<category term="${escapeXml(item.category)}"/>` : null,
      item.description ? `<summary>${escapeXml(item.description)}</summary>` : null,
      item.html ? `<content type="html">${escapeXml(item.html)}</content>` : null,
      item.enclosure
        ? `<link rel="enclosure" type="image/png" href="${escapeXml(mediaUrl(baseUrl, feed.name, item.id))}"/>`
        : null,
    ].filter(Boolean)
    return `  <entry>\n    ${lines.join('\n    ')}\n  </entry>`
  })
  return `<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Fixture: ${escapeXml(feed.name)}</title>
  <id>${escapeXml(feedUrl(baseUrl, feed.name))}</id>
  <link href="${escapeXml(feedUrl(baseUrl, feed.name))}?format=atom" rel="self"/>
  <updated>${updated}</updated>
${entries.join('\n')}
</feed>
`
}

function byline(authors) {
  if (authors.length === 0) return ''
  const linked = authors.map((a) => ({
    name: a.uri ? `<a rel="author" href="${escapeXml(a.uri)}">${escapeXml(a.name)}</a>` : escapeXml(a.name),
  }))
  return `<p class="byline">By ${joinNames(linked)}</p>`
}

/** A whole page, so *Extract the page from link* has something to read. */
export function renderArticle(feed, item) {
  const body =
    item.html ??
    `<p>The body of fixture item ${item.id} lives only on this page, not in the feed.</p>
<p>A second paragraph, so Readability keeps the article rather than the chrome.</p>
<p>A third, because extractors like a little length before they trust a page.</p>`
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>${escapeXml(item.title)}</title>
<meta name="description" content="${escapeXml(item.description ?? '')}">
</head>
<body>
<header><a href="/">Fixture: ${escapeXml(feed.name)}</a></header>
<main>
<article>
<h1>${escapeXml(item.title)}</h1>
${byline(authorsOf(item))}
${body}
</article>
</main>
</body>
</html>
`
}

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
  let c = n
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
  return c >>> 0
})

function crc32(buf) {
  let c = 0xffffffff
  for (const byte of buf) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8)
  return (c ^ 0xffffffff) >>> 0
}

function chunk(type, data) {
  const len = Buffer.alloc(4)
  len.writeUInt32BE(data.length)
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data])
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(body))
  return Buffer.concat([len, body, crc])
}

/**
 * A hue for item `id` that skips 190–225 (seal) and 275–310 (press).
 * Principle 5: anything that generates a colour skips both bands.
 */
export function hueFor(id) {
  const allowed = []
  for (let h = 0; h < 360; h += 5) {
    if ((h >= 190 && h <= 225) || (h >= 275 && h <= 310)) continue
    allowed.push(h)
  }
  return allowed[(Number(id) * 7) % allowed.length]
}

function hslToRgb(h, s, l) {
  const k = (n) => (n + h / 30) % 12
  const a = s * Math.min(l, 1 - l)
  const f = (n) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)))
  return [f(0), f(8), f(4)].map((v) => Math.round(v * 255))
}

const pngCache = new Map()

/** A 96×64 PNG in one flat colour per item. */
export function pngFor(id) {
  if (pngCache.has(id)) return pngCache.get(id)
  const width = 96
  const height = 64
  const [r, g, b] = hslToRgb(hueFor(id), 0.45, 0.55)
  const row = Buffer.alloc(1 + width * 3)
  for (let x = 0; x < width; x++) row.set([r, g, b], 1 + x * 3)
  const raw = Buffer.concat(Array.from({ length: height }, () => row))
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(width, 0)
  ihdr.writeUInt32BE(height, 4)
  ihdr.set([8, 2, 0, 0, 0], 8)
  const png = Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ])
  pngCache.set(id, png)
  return png
}
