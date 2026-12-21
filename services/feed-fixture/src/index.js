/**
 * RSS feed fixture for testing Auto-publish end to end. Served through Traefik at
 * https://fixtures.local.permapress.xyz (Compose profile `fixtures`) and
 * https://fixtures.permapress.xyz, for the browser and (via a network alias) for
 * Django and feed-ingest.
 *
 *   FEED_FIXTURE_PORT=1988 node src/index.js
 */
import { createServer } from 'node:http'
import { renderControlPage } from './controlPage.js'
import { pngFor, renderArticle, renderAtom, renderRss } from './render.js'
import { postUrl, renderSite } from './siteRender.js'
import { buildSite, SITE_PROFILES } from './sites.js'
import { createStore } from './store.js'

const DEFAULT_PORT = 1988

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

function send(res, status, contentType, body) {
  res.writeHead(status, {
    'Content-Type': contentType,
    'Content-Length': Buffer.byteLength(body),
    'Cache-Control': 'no-store',
  })
  res.end(body)
}

function sendJson(res, status, body) {
  send(res, status, 'application/json; charset=utf-8', JSON.stringify(body))
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/** `ghost=ghost.fixtures.local.permapress.xyz,substack=…` → `{ [host]: profile }`. */
export function parseSiteHosts(value) {
  const sites = {}
  for (const pair of String(value ?? '').split(',').map((p) => p.trim()).filter(Boolean)) {
    const [profile, host] = pair.split('=').map((p) => p.trim())
    if (!SITE_PROFILES.includes(profile) || !host) {
      throw new Error(`FEED_FIXTURE_SITES: "${pair}" is not profile=host; profiles are ${SITE_PROFILES.join(', ')}`)
    }
    sites[host.toLowerCase()] = profile
  }
  return sites
}

/** The truth file: every post and page with the addresses it is reachable at. */
function truthOf(site, baseUrl) {
  const pages = site.posts.filter((p) => p.aliasOf === null)
  return {
    profile: site.profile,
    host: site.host,
    config: site.config,
    posts: pages.map((p) => ({
      id: p.id,
      url: postUrl(site, p, baseUrl),
      canonicalUrl: postUrl(site, p, baseUrl),
      aliases: [
        ...(p.redirectFrom ? [`${baseUrl}${p.redirectFrom}`] : []),
        ...site.posts.filter((a) => a.aliasOf === p.id).map((a) => postUrl(site, a, baseUrl)),
      ],
      title: p.title,
      datePublished: p.datePublished,
      authors: p.authors,
      access: p.access,
      kind: p.kind,
      inSitemap: p.inSitemap,
      words: p.words,
      text: p.paragraphs.join('\n\n'),
      images: p.images.map((img) => ({ url: `${baseUrl}/content/images/${img.id}.png`, state: img.state })),
    })),
  }
}

/**
 * Requests for a site host (archive migration). Paths under `/_` are the staff routes: truth
 * and control. Everything else is the site, after the config's serve-time defects.
 */
function createSiteHandler({ store, sites, scheme }) {
  const built = new Map()
  const hits = new Map()

  function siteFor(host) {
    const config = store.siteConfig(host, sites[host])
    const key = JSON.stringify(config)
    if (built.get(host)?.key !== key) built.set(host, { key, site: buildSite(host, config) })
    return built.get(host).site
  }

  return async function handleSite(req, res, url, host) {
    const method = req.method === 'HEAD' ? 'GET' : (req.method ?? 'GET')
    const profile = sites[host]
    const baseUrl = `${scheme}://${host}`
    if (method === 'GET' && url.pathname === '/_truth.json') return sendJson(res, 200, truthOf(siteFor(host), baseUrl))
    if (method === 'POST' && url.pathname === '/_control/site') {
      return sendJson(res, 200, store.setSite(host, profile, await readBody(req)))
    }
    if (method === 'POST' && url.pathname === '/_control/reset') return sendJson(res, 200, store.resetSite(host, profile))
    if (method !== 'GET' || url.pathname.startsWith('/_')) return sendJson(res, 404, { error: 'Not found' })

    const site = siteFor(host)
    const { slowMs, rateLimitEvery } = site.config.defects
    if (slowMs) await sleep(slowMs)
    if (rateLimitEvery) {
      const n = (hits.get(host) ?? 0) + 1
      hits.set(host, n)
      if (n % rateLimitEvery === 0) {
        res.writeHead(429, { 'Retry-After': '1', 'Content-Type': 'text/plain; charset=utf-8' })
        return res.end('Too many requests')
      }
    }
    const out = renderSite(site, baseUrl, url.pathname, url.searchParams)
    if (!out) return sendJson(res, 404, { error: 'Not found' })
    const body = typeof out.body === 'string' ? Buffer.from(out.body) : out.body
    res.writeHead(out.status, { ...out.headers, 'Content-Length': body.length, 'Cache-Control': 'no-store' })
    return res.end(body)
  }
}

/**
 * `autocreate: false` makes the public reads (feed, article, media) 404 for a feed
 * that doesn't exist yet, so only the authed control routes can create one.
 *
 * `sites` maps a host to the site profile it serves; requests for any other host are the feeds.
 *
 * @param {{ store: ReturnType<typeof createStore>, baseUrl: string, autocreate?: boolean, sites?: Record<string, string>, siteScheme?: string }} deps
 */
export function createHandler({ store, baseUrl, autocreate = true, sites = {}, siteScheme = 'https' }) {
  const readable = (name) => (autocreate || store.has(name) ? store.feed(name) : null)
  const handleSite = createSiteHandler({ store, sites, scheme: siteScheme })

  return async function handle(req, res) {
    const url = new URL(req.url ?? '/', 'http://fixture')
    const host = String(req.headers.host ?? '').replace(/:\d+$/, '').toLowerCase()
    if (sites[host]) return handleSite(req, res, url, host)
    const parts = url.pathname.split('/').filter(Boolean)
    // feed-ingest's classify probes with HEAD; Node drops the body for HEAD itself.
    const method = req.method === 'HEAD' ? 'GET' : (req.method ?? 'GET')

    if (method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, { ok: true })
    }
    if (method === 'GET' && url.pathname === '/') {
      if (store.list().length === 0) store.feed('demo')
      return send(res, 200, 'text/html; charset=utf-8', renderControlPage(store.list(), baseUrl))
    }
    if (parts[0] !== 'feeds' || parts.length < 2) {
      return sendJson(res, 404, { error: 'Not found' })
    }

    // /feeds/{name}.xml
    if (method === 'GET' && parts.length === 2 && parts[1].endsWith('.xml')) {
      const feed = readable(parts[1].slice(0, -'.xml'.length))
      if (!feed) return sendJson(res, 404, { error: 'No such feed' })
      const fail = feed.fail
      if (fail?.timeoutMs) await sleep(fail.timeoutMs)
      if (fail?.status) return send(res, fail.status, 'text/plain; charset=utf-8', `Fixture failing with ${fail.status}`)
      if (typeof fail?.body === 'string') return send(res, 200, 'application/xml; charset=utf-8', fail.body)
      return url.searchParams.get('format') === 'atom'
        ? send(res, 200, 'application/atom+xml; charset=utf-8', renderAtom(feed, baseUrl))
        : send(res, 200, 'application/rss+xml; charset=utf-8', renderRss(feed, baseUrl))
    }

    const name = parts[1]
    const sub = parts[2]

    if (method === 'GET' && parts.length === 2) return sendJson(res, 200, store.feed(name))
    if (method === 'POST' && sub === 'items' && parts.length === 3) {
      const { preset = 'complete', ...overrides } = await readBody(req)
      return sendJson(res, 201, store.addItem(name, preset, overrides))
    }
    if (method === 'PATCH' && sub === 'items' && parts.length === 4) {
      const item = store.editItem(name, parts[3], await readBody(req))
      return item ? sendJson(res, 200, item) : sendJson(res, 404, { error: 'No such item' })
    }
    if (method === 'POST' && sub === 'fail' && parts.length === 3) {
      return sendJson(res, 200, { fail: store.setFail(name, await readBody(req)) })
    }
    if (method === 'POST' && sub === 'authors' && parts.length === 3) {
      return sendJson(res, 200, store.setAuthors(name, await readBody(req)))
    }
    if (method === 'POST' && sub === 'reset' && parts.length === 3) {
      return sendJson(res, 200, store.reset(name))
    }
    if (method === 'GET' && sub === 'articles' && parts.length === 4) {
      const item = readable(name) && store.getItem(name, parts[3])
      if (!item) return sendJson(res, 404, { error: 'No such item' })
      return send(res, 200, 'text/html; charset=utf-8', renderArticle(store.feed(name), item))
    }
    if (method === 'GET' && sub === 'media' && parts.length === 4 && parts[3].endsWith('.png')) {
      const item = readable(name) && store.getItem(name, parts[3].slice(0, -'.png'.length))
      if (!item) return sendJson(res, 404, { error: 'No such item' })
      const png = pngFor(item.id)
      res.writeHead(200, { 'Content-Type': 'image/png', 'Content-Length': png.length })
      return res.end(png)
    }
    return sendJson(res, 404, { error: 'Not found' })
  }
}

const isMain = import.meta.url === `file://${process.argv[1]}`
if (isMain) {
  const host = trimEnv(process.env.FEED_FIXTURE_HOST) ?? '0.0.0.0'
  const port = Number(trimEnv(process.env.FEED_FIXTURE_PORT) || DEFAULT_PORT)
  const baseUrl = (trimEnv(process.env.FEED_FIXTURE_BASE_URL) ?? `http://feed-fixture:${port}`).replace(/\/$/, '')
  const autocreate = trimEnv(process.env.FEED_FIXTURE_AUTOCREATE) !== 'false'
  const sites = parseSiteHosts(process.env.FEED_FIXTURE_SITES)
  const store = createStore({ statePath: trimEnv(process.env.FEED_FIXTURE_STATE) })
  const handle = createHandler({ store, baseUrl, autocreate, sites })
  createServer((req, res) => {
    handle(req, res).catch((err) => {
      const status = err.statusCode ?? (err instanceof SyntaxError ? 400 : 500)
      if (status >= 500) console.error(err)
      if (!res.headersSent) sendJson(res, status, { error: err.message })
    })
  }).listen(port, host, () => {
    console.log(`feed-fixture listening on http://${host}:${port} (items link to ${baseUrl})`)
  })
}
