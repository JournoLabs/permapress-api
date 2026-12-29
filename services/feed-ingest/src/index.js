/**
 * Internal feed-ingest sidecar: parse RSS, applyMapping, article HTML extract,
 * URL classify / file fetch for PermaPress feed map resolve (0113), the archive
 * document an assembled html is written as (0174, 0177), and Re-publish's polite reads
 * (`/fetch-text`, `/inspect`).
 * Not exposed on public Traefik — Django reaches it on the Docker network.
 *
 *   FEED_INGEST_PORT=1986 node src/index.js
 */
import { createServer } from 'node:http'
import { fileURLToPath } from 'node:url'
import {
  applyMapping,
  rssItemToSources,
  rssXmlToSources,
} from '@seedprotocol/mapping'
import Parser from 'rss-parser'
import { assembleArchive } from './archive.generated.js'
import { classifyUrl } from './classifyUrl.js'
import { extractFromUrl, pageImagesFromUrl } from './extractFromUrl.js'
import { fetchFeed } from './fetchFeed.js'
import { fetchFile } from './fetchFile.js'
import { fetchText, inspectUrl } from './fetchText.js'
import { flattenRssItemMedia } from './flattenRssItem.js'
import { readJsonBody, trimEnv } from './http-util.js'

const DEFAULT_PORT = 1986
// feed-publish's limit, because /archive and /apply carry the same post before it is sealed: its
// html with every image inlined as base64. /parse and /sources need less, a feed of at most 20 MiB.
const MAX_BODY_BYTES = 160 * 1024 * 1024

const parser = new Parser({
  customFields: {
    item: [
      'featureImage',
      'feature_image',
      'content:encoded',
      'seedUid',
      'SeedUid',
      ['media:content', 'media:content'],
      ['media:thumbnail', 'media:thumbnail'],
    ],
  },
})

/** The archive head fields Django sends, string-typed; anything else is dropped. */
function archiveHeadFrom(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const head = {}
  for (const key of ['title', 'summary', 'datePublished', 'featureImage']) {
    if (typeof raw[key] === 'string') head[key] = raw[key]
  }
  if (Array.isArray(raw.authors)) {
    head.authors = raw.authors.filter((name) => typeof name === 'string')
  }
  return head
}

function sendJson(res, status, body) {
  const payload = JSON.stringify(body)
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(payload),
  })
  res.end(payload)
}

function toPlainItem(item) {
  try {
    return flattenRssItemMedia(JSON.parse(JSON.stringify(item)))
  } catch {
    return flattenRssItemMedia({ ...item })
  }
}

/** The feed as `reader` parses it, or a 422 when the body isn't one. */
async function readFeed(reader, xml) {
  try {
    return await reader.parseString(xml)
  } catch (cause) {
    const err = new Error('Not a feed', { cause })
    err.statusCode = 422
    throw err
  }
}

async function parseXmlToItems(xml) {
  const feed = await readFeed(parser, xml)
  return (feed.items ?? []).map(toPlainItem)
}

// Apart from `parser`, so no field is added to an item a saved map reads.
const siteParser = new Parser({
  customFields: {
    feed: [['link', 'links', { keepArray: true }]],
    item: [
      ['dc:creator', 'creators', { keepArray: true }],
      ['author', 'authors', { keepArray: true }],
    ],
  },
})

/** An element's text, whether xml2js gave it as a string or, with attributes, as an object. */
function textOf(value) {
  const text = typeof value === 'string' ? value : value?._
  return typeof text === 'string' ? text.trim() : ''
}

/** Everyone an item credits: each dc:creator, else each author (Atom's by its name). */
function creditedOn(item) {
  const creators = (item.creators ?? []).map(textOf).filter(Boolean)
  if (creators.length > 0) return creators
  return (item.authors ?? [])
    .flatMap((author) => (Array.isArray(author?.name) ? author.name : [author]))
    .map(textOf)
    .filter(Boolean)
}

/**
 * The site a feed says it belongs to, every name its items credit, each once, and the names
 * each item credits, in the feed's order.
 * An Atom `self` link is the feed's own address, so it is never the site.
 */
export async function siteOfFeed(xml) {
  const feed = await readFeed(siteParser, xml)
  let link = ''
  for (const candidate of feed.links ?? []) {
    const rel = candidate?.$?.rel
    if (rel && rel !== 'alternate') continue
    link = textOf(candidate) || String(candidate?.$?.href ?? '').trim()
    if (link) break
  }
  const credits = (feed.items ?? []).map(creditedOn)
  return { link: link || null, authors: [...new Set(credits.flat())], credits }
}

/** The mappings applyMapping runs. Django applies the extract and file edges itself. */
export function sidecarMappings(mappings) {
  return mappings.filter((m) => {
    if (!m || typeof m.sourceId !== 'string') return false
    if (m.resolve === 'extract' || m.resolve === 'file') return false
    // Legacy host ids until pipelines are rewritten.
    if (m.sourceId.startsWith('resolve:')) return false
    return true
  })
}

/** What an error may add to its answer, in this order, and the type it must have. */
const ERROR_FIELDS = { upstreamStatus: 'number', finalUrl: 'string', retryAfter: 'string' }

/** `status` is for an error that carries none; `fields` are the ERROR_FIELDS the route answers. */
function sendError(res, err, { status = 500, fields = [] } = {}) {
  const out = { error: err instanceof Error ? err.message : String(err) }
  for (const [field, type] of Object.entries(ERROR_FIELDS)) {
    if (fields.includes(field) && typeof err?.[field] === type) out[field] = err[field]
  }
  sendJson(res, typeof err?.statusCode === 'number' ? err.statusCode : status, out)
}

/** Answers what `read` makes of the body's url: a 400 without one, `sendError`'s if it throws. */
async function answerUrl(res, body, read, onError) {
  const { url } = body
  if (typeof url !== 'string' || !url.trim()) {
    sendJson(res, 400, { error: 'Missing url' })
    return
  }
  try {
    sendJson(res, 200, await read(url.trim()))
  } catch (err) {
    sendError(res, err, onError)
  }
}

/** A file as `/fetch-file` answers it. Over `maxBytes` it is reported, not returned: no base64. */
async function fileAnswer(url, maxBytes) {
  if (maxBytes !== undefined && !(Number.isSafeInteger(maxBytes) && maxBytes > 0)) {
    const err = new Error('maxBytes must be a positive whole number')
    err.statusCode = 400
    throw err
  }
  const { bytes, byteLength, contentType, finalUrl } = await fetchFile(url, { keepBytes: maxBytes })
  const file = { contentType, finalUrl, byteLength }
  if (bytes) file.base64 = bytes.toString('base64')
  return file
}

export async function handle(req, res) {
  const url = req.url ?? '/'
  const pathname = url.split('?', 1)[0]

  if (req.method === 'GET' && (pathname === '/health' || pathname === '/')) {
    sendJson(res, 200, { ok: true })
    return
  }

  if (req.method !== 'POST') {
    sendJson(res, 405, { error: 'Method not allowed' })
    return
  }

  let body
  try {
    body = await readJsonBody(req, MAX_BODY_BYTES)
  } catch (err) {
    const tooLarge = err?.statusCode === 413
    sendJson(res, tooLarge ? 413 : 400, { error: tooLarge ? err.message : 'Invalid JSON' })
    return
  }

  try {
    if (pathname === '/parse') {
      const xml = body.xml
      if (typeof xml !== 'string' || !xml.trim()) {
        sendJson(res, 400, { error: 'Missing xml' })
        return
      }
      const items = await parseXmlToItems(xml)
      sendJson(res, 200, body.site === true ? { items, site: await siteOfFeed(xml) } : { items })
      return
    }

    if (pathname === '/sources') {
      const xml = body.xml
      if (typeof xml !== 'string' || !xml.trim()) {
        sendJson(res, 400, { error: 'Missing xml' })
        return
      }
      const items = await parseXmlToItems(xml)
      const result = {
        channel: {},
        items: items.map((item) => rssItemToSources(item)),
      }
      try {
        const fromPkg = await rssXmlToSources(xml)
        result.channel = fromPkg.channel
      } catch {
        // channel title optional
      }
      sendJson(res, 200, result)
      return
    }

    if (pathname === '/apply') {
      const rawItem = body.rawItem
      const mappingDocument = body.mappingDocument
      const targets = body.targets
      if (!rawItem || typeof rawItem !== 'object') {
        sendJson(res, 400, { error: 'Missing rawItem' })
        return
      }
      if (!mappingDocument || typeof mappingDocument !== 'object') {
        sendJson(res, 400, { error: 'Missing mappingDocument' })
        return
      }
      if (!Array.isArray(targets)) {
        sendJson(res, 400, { error: 'Missing targets' })
        return
      }
      const mappings = Array.isArray(mappingDocument.mappings)
        ? mappingDocument.mappings
        : []
      const sources = rssItemToSources(rawItem)
      const propertyBag = applyMapping(sources, sidecarMappings(mappings), targets)
      sendJson(res, 200, { propertyBag })
      return
    }

    if (pathname === '/archive') {
      const head = archiveHeadFrom(body.head)
      if (!head) {
        sendJson(res, 400, { error: 'Missing head' })
        return
      }
      if (typeof body.body !== 'string') {
        sendJson(res, 400, { error: 'Missing body' })
        return
      }
      sendJson(res, 200, { html: assembleArchive(head, body.body) })
      return
    }

    if (pathname === '/extract') {
      const opts = { allowEmpty: body.allowEmpty === true, archive: body.archive === true }
      // Re-publish keeps the host's turn by finalUrl and retryAfter (archive reads).
      const fields = ['upstreamStatus', 'finalUrl', 'retryAfter']
      await answerUrl(res, body, (url) => extractFromUrl(url, opts), { fields })
      return
    }

    if (pathname === '/page-images') {
      await answerUrl(res, body, pageImagesFromUrl, { fields: ['upstreamStatus'] })
      return
    }

    if (pathname === '/classify') {
      await answerUrl(res, body, (url) => classifyUrl(url))
      return
    }

    if (pathname === '/fetch-text') {
      const accept = typeof body.accept === 'string' ? body.accept : undefined
      await answerUrl(res, body, (url) => fetchText(url, { accept }), { status: 502 })
      return
    }

    if (pathname === '/inspect') {
      await answerUrl(res, body, inspectUrl, { status: 502 })
      return
    }

    if (pathname === '/fetch-feed') {
      const onError = { status: 502, fields: ['upstreamStatus'] }
      await answerUrl(res, body, (url) => fetchFeed(url), onError)
      return
    }

    if (pathname === '/fetch-file') {
      const onError = { fields: ['upstreamStatus'] }
      await answerUrl(res, body, (url) => fileAnswer(url, body.maxBytes), onError)
      return
    }

    sendJson(res, 404, { error: 'Not found' })
  } catch (err) {
    sendError(res, err)
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const host = trimEnv(process.env.FEED_INGEST_HOST) ?? '0.0.0.0'
  const port = Number(trimEnv(process.env.FEED_INGEST_PORT) || DEFAULT_PORT)
  createServer(handle).listen(port, host, () => {
    console.log(`feed-ingest listening on http://${host}:${port}`)
  })
}
