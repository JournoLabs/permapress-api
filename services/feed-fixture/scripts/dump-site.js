/**
 * Print every route of a generated site that discovery can reach, rendered in-process, with
 * its truth, for Django's Re-publish tests (permapress_api/auto_publish/tests/fixtures/sites).
 *
 *   node scripts/dump-site.js ghost posts=24 paywalled=0.2 notAPost=2 > ghost.json
 *
 * The site's base is `https://{profile}.test`. Each route is keyed by path plus query, as
 * discovery asks for it: `{ status, contentType, body, location? }`. Routes that answer 404
 * are left out.
 */
import { buildSite, normalizeSiteConfig } from '../src/sites.js'
import { postUrl, renderSite } from '../src/siteRender.js'

const NUMBER_KEYS = ['posts', 'seed', 'authors']

function parseArgs(args) {
  const raw = { defects: {} }
  for (const arg of args) {
    const at = arg.indexOf('=')
    if (at < 1) throw new Error(`Expected key=value, got "${arg}"`)
    const key = arg.slice(0, at)
    const value = arg.slice(at + 1)
    if (NUMBER_KEYS.includes(key)) raw[key] = Number(value)
    else raw.defects[key] = key === 'robotsDisallow' ? value : Number(value)
  }
  return raw
}

const [profile, ...rest] = process.argv.slice(2)
const host = `${profile}.test`
const base = `https://${host}`
const site = buildSite(host, normalizeSiteConfig(profile, parseArgs(rest)))

const routes = {}
const queue = []
const queued = new Set()

function want(key) {
  if (queued.has(key)) return
  queued.add(key)
  queue.push(key)
}

function render(key) {
  const url = new URL(key, base)
  const res = renderSite(site, base, url.pathname, url.searchParams)
  if (!res) return null
  const body = Buffer.isBuffer(res.body) ? null : String(res.body ?? '')
  if (body === null) return null
  const route = { status: res.status, contentType: res.headers?.['Content-Type'] ?? '', body }
  if (res.headers?.Location) route.location = res.headers.Location
  return route
}

// Entry points discovery asks for, whether or not anything links them.
for (const key of [
  '/',
  '/robots.txt',
  '/sitemap.xml',
  '/sitemap-posts.xml',
  '/wp-sitemap.xml',
  '/about',
  '/about/',
  '/rss/',
  '/feed',
  '/feed/',
  '/feed.xml',
  '/archive',
]) {
  want(key)
}
for (let page = 2; page <= 200; page++) want(`/feed/?paged=${page}`)
// Discovery moves the offset on by the rows each page returned.
for (let offset = 0; offset <= site.posts.length; offset++) {
  want(`/api/v1/archive?sort=new&offset=${offset}&limit=50`)
}
for (const post of site.posts) {
  want(new URL(postUrl(site, post, base)).pathname)
  if (post.redirectFrom) want(post.redirectFrom)
}

const URL_RE = /https?:\/\/[^"'<>\s\\]+/g
while (queue.length) {
  const key = queue.shift()
  if (key.startsWith('/content/images/')) continue
  const route = render(key)
  // A missing route answers 404 in the tests' fake fetcher too.
  if (!route || route.status === 404) continue
  routes[key] = route
  for (const found of route.body.match(URL_RE) ?? []) {
    if (!found.startsWith(`${base}/`)) continue
    const url = new URL(found.replaceAll('&amp;', '&'))
    want(`${url.pathname}${url.search}`)
  }
}

const truth = site.posts
  .filter((p) => p.aliasOf === null)
  .map((p) => ({
    id: p.id,
    url: postUrl(site, p, base),
    canonicalUrl: postUrl(site, p, base),
    aliases: [
      ...(p.redirectFrom ? [`${base}${p.redirectFrom}`] : []),
      ...site.posts.filter((a) => a.aliasOf === p.id).map((a) => postUrl(site, a, base)),
    ],
    title: p.title,
    datePublished: p.datePublished,
    authors: p.authors,
    access: p.access,
    kind: p.kind,
    inSitemap: p.inSitemap,
  }))

process.stdout.write(`${JSON.stringify({ host, base, config: site.config, routes, truth: { posts: truth } })}\n`)
