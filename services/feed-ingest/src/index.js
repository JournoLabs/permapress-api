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

const DEFAULT_PORT = 1986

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

function trimEnv(value) {
  const trimmed = value?.trim()
  return trimmed || undefined
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      try {
        const raw = Buffer.concat(chunks).toString('utf8')
        resolve(raw ? JSON.parse(raw) : {})
      } catch (err) {
        reject(err)
      }
    })
    req.on('error', reject)
  })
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

async function parseXmlToItems(xml) {
  const feed = await parser.parseString(xml)
  return (feed.items ?? []).map(toPlainItem)
}

const host = trimEnv(process.env.FEED_INGEST_HOST) ?? '0.0.0.0'
const port = Number(trimEnv(process.env.FEED_INGEST_PORT) || DEFAULT_PORT)

const server = createServer(async (req, res) => {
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
    body = await readBody(req)
  } catch {
    sendJson(res, 400, { error: 'Invalid JSON' })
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
      sendJson(res, 200, { items })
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
      // Extract/file stay host-applied. Lookup edges go through sync applyMapping (0.7).
      const ordinary = mappings.filter((m) => {
        if (!m || typeof m.sourceId !== 'string') return false
        if (m.resolve === 'extract' || m.resolve === 'file') return false
        // Legacy host ids until pipelines are rewritten.
        if (m.sourceId.startsWith('resolve:')) return false
        return true
      })
      const sources = rssItemToSources(rawItem)
      const propertyBag = applyMapping(sources, ordinary, targets)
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
      const pageUrl = body.url
      if (typeof pageUrl !== 'string' || !pageUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      try {
        const result = await extractFromUrl(pageUrl.trim(), {
          allowEmpty: body.allowEmpty === true,
          archive: body.archive === true,
        })
        sendJson(res, 200, result)
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 500
        const out = { error: message }
        if (typeof err?.upstreamStatus === 'number') out.upstreamStatus = err.upstreamStatus
        // Re-publish keeps the host's turn by these (archive reads).
        if (typeof err?.finalUrl === 'string') out.finalUrl = err.finalUrl
        if (typeof err?.retryAfter === 'string') out.retryAfter = err.retryAfter
        sendJson(res, status, out)
      }
      return
    }

    if (pathname === '/page-images') {
      const pageUrl = body.url
      if (typeof pageUrl !== 'string' || !pageUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      try {
        sendJson(res, 200, await pageImagesFromUrl(pageUrl.trim()))
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 500
        const out = { error: message }
        if (typeof err?.upstreamStatus === 'number') out.upstreamStatus = err.upstreamStatus
        sendJson(res, status, out)
      }
      return
    }

    if (pathname === '/classify') {
      const pageUrl = body.url
      if (typeof pageUrl !== 'string' || !pageUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      try {
        const result = await classifyUrl(pageUrl.trim())
        sendJson(res, 200, result)
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 500
        sendJson(res, status, { error: message })
      }
      return
    }

    if (pathname === '/fetch-text' || pathname === '/inspect') {
      const pageUrl = body.url
      if (typeof pageUrl !== 'string' || !pageUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      const accept = typeof body.accept === 'string' ? body.accept : undefined
      try {
        const result =
          pathname === '/inspect'
            ? await inspectUrl(pageUrl.trim())
            : await fetchText(pageUrl.trim(), { accept })
        sendJson(res, 200, result)
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 502
        sendJson(res, status, { error: message })
      }
      return
    }

    if (pathname === '/fetch-feed') {
      const feedUrl = body.url
      if (typeof feedUrl !== 'string' || !feedUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      try {
        sendJson(res, 200, await fetchFeed(feedUrl.trim()))
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 502
        const out = { error: message }
        if (typeof err?.upstreamStatus === 'number') out.upstreamStatus = err.upstreamStatus
        sendJson(res, status, out)
      }
      return
    }

    if (pathname === '/fetch-file') {
      const pageUrl = body.url
      if (typeof pageUrl !== 'string' || !pageUrl.trim()) {
        sendJson(res, 400, { error: 'Missing url' })
        return
      }
      try {
        const { bytes, contentType, finalUrl } = await fetchFile(pageUrl.trim())
        sendJson(res, 200, {
          contentType,
          finalUrl,
          base64: bytes.toString('base64'),
          byteLength: bytes.byteLength,
        })
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err)
        const status = typeof err?.statusCode === 'number' ? err.statusCode : 500
        const out = { error: message }
        if (typeof err?.upstreamStatus === 'number') out.upstreamStatus = err.upstreamStatus
        sendJson(res, status, out)
      }
      return
    }

    sendJson(res, 404, { error: 'Not found' })
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err)
    sendJson(res, 500, { error: message })
  }
})

server.listen(port, host, () => {
  console.log(`feed-ingest listening on http://${host}:${port}`)
})
