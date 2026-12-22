/**
 * Inspect for Re-publish (archive migration): what a post page says about itself, read from
 * its head and the start of its body, without extracting it. Django decides from this whether
 * a candidate is kept, and why not.
 */
import { Readability } from '@mozilla/readability'
import { JSDOM } from 'jsdom'
import { extractJsonLdTypes } from './extractArticle.js'

const POST_TYPES = new Set([
  'Article',
  'BlogPosting',
  'NewsArticle',
  'Report',
  'ScholarlyArticle',
  'SocialMediaPosting',
])

/** Platform paywall markers; the first that matches names the signal. */
const PAYWALL_MARKERS = [
  '.gh-post-upgrade-cta',
  '.post-upgrade-cta',
  'article.post-access-paid',
  'article.post-access-members',
  '.paywall',
  '[data-testid="paywall"]',
  '.pmpro_content_message',
  '.mepr-unauthorized-message',
  '.rcp_restricted',
  '.wc-memberships-restriction-message',
  '.swpm-post-not-logged-in-msg',
]

const WORDS_PER_MINUTE = 230
const SHORT_BODY_RATIO = 3
const SUBSCRIBE_END_WORDS = 300
const SUBSCRIBE_RE = /\b(subscribe|sign up|sign in|become a (paid )?member|upgrade)\b/i
const FEED_TYPES = new Set(['application/rss+xml', 'application/atom+xml'])
const BLOCKS = 'p,h1,h2,h3,h4,h5,h6,li,blockquote,pre,figcaption,div,section,aside,td'

function text(value) {
  const t = typeof value === 'string' ? value.trim() : ''
  return t || null
}

function absolute(url, base) {
  if (!url) return null
  try {
    return new URL(url, base).href
  } catch {
    return null
  }
}

function meta(doc, key) {
  const el = doc.querySelector(`meta[property="${key}"], meta[name="${key}"]`)
  return text(el?.getAttribute('content'))
}

function metaAll(doc, key) {
  return [...doc.querySelectorAll(`meta[property="${key}"], meta[name="${key}"]`)]
    .map((el) => text(el.getAttribute('content')))
    .filter(Boolean)
}

/** Every JSON-LD node on the page, `@graph` members included. */
function jsonLdNodes(doc) {
  const nodes = []
  for (const script of doc.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const data = JSON.parse(script.textContent ?? '')
      for (const node of Array.isArray(data) ? data : [data]) {
        if (!node || typeof node !== 'object') continue
        nodes.push(node)
        if (Array.isArray(node['@graph'])) nodes.push(...node['@graph'].filter((n) => n && typeof n === 'object'))
      }
    } catch {
      // skip invalid JSON
    }
  }
  return nodes
}

function typesOf(node) {
  const type = node['@type']
  return (Array.isArray(type) ? type : [type]).filter((t) => typeof t === 'string')
}

/** The node that describes the post: the first of a post type, else the first that dates itself. */
function postNode(nodes) {
  return (
    nodes.find((n) => typesOf(n).some((t) => POST_TYPES.has(t))) ??
    nodes.find((n) => typeof n.datePublished === 'string') ??
    null
  )
}

function validDate(value) {
  const t = text(value)
  return t && !Number.isNaN(Date.parse(t)) ? t : null
}

/** JSON-LD `datePublished`, then `article:published_time`, then the first `<time>` in the article. */
function datePublishedOf(doc, node) {
  return (
    validDate(node?.datePublished) ??
    validDate(meta(doc, 'article:published_time')) ??
    validDate(doc.querySelector('article time[datetime]')?.getAttribute('datetime')) ??
    null
  )
}

function names(value) {
  const list = Array.isArray(value) ? value : [value]
  return list
    .map((a) => (typeof a === 'string' ? a : a && typeof a === 'object' ? a.name : null))
    .map((a) => text(typeof a === 'string' ? a : null))
    .filter(Boolean)
}

function isUrl(value) {
  return /^https?:\/\//i.test(value)
}

function authorsOf(doc, node) {
  const fromLd = node ? names(node.author) : []
  if (fromLd.length) return fromLd
  const metaAuthor = meta(doc, 'author')
  if (metaAuthor) return [metaAuthor]
  return metaAll(doc, 'article:author').filter((a) => !isUrl(a))
}

function imageOf(doc, node, base) {
  const og = meta(doc, 'og:image')
  if (og) return absolute(og, base)
  const image = node?.image
  const first = Array.isArray(image) ? image[0] : image
  const url = typeof first === 'string' ? first : first?.url
  return absolute(text(url), base)
}

function titleOf(doc, node) {
  return (
    meta(doc, 'og:title') ??
    text(typeof node?.headline === 'string' ? node.headline : null) ??
    text(doc.querySelector('title')?.textContent) ??
    text(doc.querySelector('h1')?.textContent)
  )
}

/** Either signal saying post is enough; a page is not a post only when a signal names something else and none says post. */
function isPostOf(ogType, jsonLdTypes) {
  if (ogType?.toLowerCase() === 'article') return true
  if (jsonLdTypes.some((t) => POST_TYPES.has(t))) return true
  return !ogType && jsonLdTypes.length === 0
}

/** `PT5M`, `PT1H2M`, `5` → minutes. */
function minutesOf(value) {
  if (typeof value === 'number') return value
  const t = text(value)
  if (!t) return null
  const iso = t.match(/^P(?:T)?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$/i)
  if (iso && (iso[1] || iso[2] || iso[3])) {
    return Number(iso[1] ?? 0) * 60 + Number(iso[2] ?? 0) + Number(iso[3] ?? 0) / 60
  }
  const plain = t.match(/(\d+(?:\.\d+)?)\s*min/i)
  return plain ? Number(plain[1]) : null
}

function statedWordsOf(doc, node) {
  const count = Number(node?.wordCount)
  if (Number.isFinite(count) && count > 0) return Math.round(count)
  const required = minutesOf(node?.timeRequired)
  if (required) return Math.round(required * WORDS_PER_MINUTE)
  for (const el of doc.querySelectorAll('meta[name^="twitter:data"]')) {
    const content = text(el.getAttribute('content'))
    const minutes = content && /min/i.test(content) ? minutesOf(content) : null
    if (minutes) return Math.round(minutes * WORDS_PER_MINUTE)
  }
  return null
}

function countWords(value) {
  return (value ?? '').split(/\s+/).filter(Boolean).length
}

/** The body as Readability reads it, from a clone; the page itself when Readability finds none. */
function bodyOf(doc, url) {
  let article = null
  try {
    article = new Readability(doc.cloneNode(true)).parse()
  } catch {
    article = null
  }
  if (article?.content) {
    return new JSDOM(`<!doctype html><body>${article.content}</body>`, { url }).window.document.body
  }
  return doc.querySelector('article') ?? doc.body
}

/** The text of the body's last block that has text and no block inside it with text. */
function lastBlockText(body) {
  const blocks = [...body.querySelectorAll(BLOCKS)].filter((el) => text(el.textContent))
  const leaves = blocks.filter((el) => ![...el.querySelectorAll(BLOCKS)].some((c) => text(c.textContent)))
  return text(leaves.at(-1)?.textContent) ?? text(body.textContent) ?? ''
}

/** The platform the page names, as discovery's detect_platform reads a home page. */
function platformOf(doc, html) {
  const generator = (meta(doc, 'generator') ?? '').toLowerCase()
  if (generator.startsWith('ghost')) return 'ghost'
  if (html.includes('substackcdn.com')) return 'substack'
  if (generator.startsWith('wordpress') || html.includes('/wp-content/')) return 'wordpress'
  return ''
}

function notFree(value) {
  return value === false || (typeof value === 'string' && value.trim().toLowerCase() === 'false')
}

/**
 * @param {string} platform `''` when the page names none: a closing subscribe prompt
 *   then marks it unknown at any length, since no platform marker would say so.
 */
function accessOf(doc, wordEstimate, statedWords, body, platform, nodes) {
  for (const selector of PAYWALL_MARKERS) {
    if (doc.querySelector(selector)) return { access: 'paywalled', accessSignal: selector }
  }
  if (nodes.some((n) => notFree(n.isAccessibleForFree))) {
    return { access: 'paywalled', accessSignal: 'isAccessibleForFree' }
  }
  const tier = (meta(doc, 'article:content_tier') ?? '').toLowerCase()
  if (tier === 'locked' || tier === 'metered') return { access: 'paywalled', accessSignal: 'content-tier' }
  if (statedWords && statedWords >= SHORT_BODY_RATIO * wordEstimate) {
    return { access: 'unknown', accessSignal: 'short-body' }
  }
  // Readability drops a gate from the text it keeps, so a page with no platform is also
  // read at its own <article>'s end.
  const article = platform ? null : doc.querySelector('article')
  const endsInPrompt =
    SUBSCRIBE_RE.test(lastBlockText(body)) || (article !== null && SUBSCRIBE_RE.test(lastBlockText(article)))
  if ((!platform || wordEstimate < SUBSCRIBE_END_WORDS) && endsInPrompt) {
    return { access: 'unknown', accessSignal: 'subscribe-end' }
  }
  return { access: 'public', accessSignal: '' }
}

function feedUrlsOf(doc, base) {
  const urls = []
  for (const link of doc.querySelectorAll('link[rel~="alternate"][href]')) {
    const type = (link.getAttribute('type') ?? '').split(';')[0].trim().toLowerCase()
    if (!FEED_TYPES.has(type)) continue
    const url = absolute(link.getAttribute('href'), base)
    if (url && !urls.includes(url)) urls.push(url)
  }
  return urls
}

/**
 * @param {string} html
 * @param {string} url the page's final URL, which relative links resolve against
 */
export function inspectHtml(html, url) {
  const doc = new JSDOM(html, { url }).window.document
  const nodes = jsonLdNodes(doc)
  const node = postNode(nodes)
  const ogType = meta(doc, 'og:type')
  const jsonLdTypes = extractJsonLdTypes(doc)
  const body = bodyOf(doc, url)
  const wordEstimate = countWords(body.textContent)
  const statedWords = statedWordsOf(doc, node)
  const canonical = doc.querySelector('link[rel~="canonical"][href]')?.getAttribute('href')
  return {
    canonicalUrl: absolute(text(canonical), url),
    ogType,
    jsonLdTypes,
    isPost: isPostOf(ogType, jsonLdTypes),
    title: titleOf(doc, node),
    datePublished: datePublishedOf(doc, node),
    authors: authorsOf(doc, node),
    featureImageUrl: imageOf(doc, node, url),
    tags: metaAll(doc, 'article:tag'),
    wordEstimate,
    statedWords,
    // Readability drops figures that sit outside the post's text block; the article holds them.
    imageCount: (doc.querySelector('article') ?? body).querySelectorAll('img').length,
    ...accessOf(doc, wordEstimate, statedWords, body, platformOf(doc, html), nodes),
    feedUrls: feedUrlsOf(doc, url),
  }
}
