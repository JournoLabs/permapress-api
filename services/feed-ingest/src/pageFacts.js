/**
 * What a page says about itself, read by one set of rules for `/inspect` and `/extract`, so a
 * Re-published post has the title and image a portfolio clip of the same page gets. The date
 * isn't here: each reads it in its own order (the README says which).
 */

/** The JSON-LD types that make a node a post. */
export const POST_TYPES = new Set([
  'Article',
  'BlogPosting',
  'NewsArticle',
  'Report',
  'ScholarlyArticle',
  'SocialMediaPosting',
])

/** An og:image the page marks narrower than this is an icon or a tracking pixel. */
const MIN_IMAGE_WIDTH = 200

/** The trimmed string, or null when it's blank or not a string. */
export function text(value) {
  const t = typeof value === 'string' ? value.trim() : ''
  return t || null
}

/** `url` against `base`, or null when it's missing or isn't a URL. */
export function absolute(url, base) {
  if (!url) return null
  try {
    return new URL(url, base).href
  } catch {
    return null
  }
}

/**
 * The content of the first `<meta>` named `key`. Pages write og: and twitter: keys under either
 * attribute, so both are read unless `attr` names one.
 *
 * @param {Document} doc
 * @param {string} key
 * @param {'property' | 'name'} [attr]
 */
export function meta(doc, key, attr) {
  const attrs = attr ? [attr] : ['property', 'name']
  const el = doc.querySelector(attrs.map((a) => `meta[${a}="${key}"]`).join(', '))
  return text(el?.getAttribute('content'))
}

/** Every JSON-LD node on the page, `@graph` members included. */
export function jsonLdNodes(doc) {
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

/** The first node of a post type, or null. */
export function articleNode(nodes) {
  return nodes.find((n) => [n['@type']].flat().some((t) => POST_TYPES.has(t))) ?? null
}

/** The node that describes the post: `articleNode`, else the first that dates itself. */
export function postNode(nodes) {
  return articleNode(nodes) ?? nodes.find((n) => typeof n.datePublished === 'string') ?? null
}

/** `og:title`, `twitter:title`, the JSON-LD headline, `<title>`, then the first `<h1>`. */
export function titleOf(doc, node) {
  return (
    meta(doc, 'og:title') ??
    meta(doc, 'twitter:title') ??
    text(node?.headline) ??
    text(doc.querySelector('title')?.textContent) ??
    text(doc.querySelector('h1')?.textContent?.replace(/\s+/g, ' '))
  )
}

/**
 * `og:image` unless the page marks it too narrow, `twitter:image`, then the JSON-LD image (the
 * first of a list). An address that isn't a URL is passed over.
 */
export function imageOf(doc, node, base) {
  const narrow = parseInt(meta(doc, 'og:image:width') ?? '', 10) < MIN_IMAGE_WIDTH
  const image = [node?.image].flat()[0]
  return (
    absolute(narrow ? null : meta(doc, 'og:image'), base) ??
    absolute(meta(doc, 'twitter:image'), base) ??
    absolute(text(typeof image === 'string' ? image : image?.url), base)
  )
}
