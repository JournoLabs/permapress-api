import { Readability } from '@mozilla/readability'
import { JSDOM } from 'jsdom'
import { absolute, articleNode, imageOf, jsonLdNodes, meta, postNode, text, titleOf } from './pageFacts.js'

const FLATTEN_WRAPPER_TAGS = new Set(['DIV', 'ARTICLE', 'SECTION', 'HEADER'])

/** `url` against `base`, or as the page wrote it when it isn't a URL. */
function resolveUrl(url, base) {
  return absolute(url, base) ?? url
}

/** Every JSON-LD `@type` the page names, top-level, in arrays or in a `@graph`, each once. */
export function extractJsonLdTypes(doc) {
  const types = new Set()
  for (const script of doc.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const data = JSON.parse(script.textContent ?? '')
      const nodes = (Array.isArray(data) ? data : [data]).flatMap((node) =>
        Array.isArray(node?.['@graph']) ? [node, ...node['@graph']] : [node],
      )
      for (const node of nodes) {
        const type = node?.['@type']
        for (const t of Array.isArray(type) ? type : [type]) {
          if (typeof t === 'string' && t.trim()) types.add(t.trim())
        }
      }
    } catch {
      // skip invalid JSON
    }
  }
  return [...types]
}

/**
 * The icons a page names for a Site's media slot (permapress 0210): its apple-touch-icons with
 * their declared `sizes`, and its web manifest, whose icons the caller reads.
 */
export function extractPageIcons(doc, baseUrl) {
  const icons = []
  for (const el of doc.querySelectorAll('link[rel][href]')) {
    const rels = (el.getAttribute('rel') ?? '').toLowerCase().split(/\s+/)
    if (!rels.includes('apple-touch-icon') && !rels.includes('apple-touch-icon-precomposed')) continue
    const href = text(el.getAttribute('href'))
    if (!href) continue
    const icon = { url: resolveUrl(href, baseUrl) }
    const sizes = text(el.getAttribute('sizes'))
    if (sizes) icon.sizes = sizes
    icons.push(icon)
  }
  const manifest = text(doc.querySelector('link[rel~="manifest"][href]')?.getAttribute('href'))
  return { icons, manifestUrl: manifest ? resolveUrl(manifest, baseUrl) : undefined }
}

const PAGE_ICON_RELS = new Set(['apple-touch-icon', 'apple-touch-icon-precomposed', 'fluid-icon'])

function positiveInt(value) {
  const n = parseInt(value ?? '', 10)
  return Number.isFinite(n) && n > 0 ? n : undefined
}

/** Every `image` a JSON-LD node names, in `@graph`, arrays and nested nodes such as `mainEntity`. */
function jsonLdImages(node, out, depth = 0) {
  if (depth > 4 || !node || typeof node !== 'object') return
  if (Array.isArray(node)) {
    for (const item of node) jsonLdImages(item, out, depth + 1)
    return
  }
  const image = node.image
  for (const item of Array.isArray(image) ? image : [image]) {
    if (text(item)) out.push({ url: item.trim() })
    else if (item && typeof item === 'object' && text(item.url)) {
      const ref = { url: item.url.trim() }
      const width = positiveInt(item.width)
      const height = positiveInt(item.height)
      if (width) ref.width = width
      if (height) ref.height = height
      out.push(ref)
    }
  }
  for (const [key, value] of Object.entries(node)) {
    if (key !== 'image' && value && typeof value === 'object') jsonLdImages(value, out, depth + 1)
  }
}

/**
 * Every image a page names, for the clip image picker (permapress 0266), in document order per
 * source: `og:image`, `twitter:image`, `json-ld`, `apple-touch-icon`, `fluid-icon`, `body`, with
 * the sizes the page declares. `mask-icon` is left out: it is a shape to tint, not an image. The
 * caller dedupes, measures and filters.
 *
 * @returns {{ images: Array<{ url: string, source: string, width?: number, height?: number, sizes?: string }>, manifestUrl?: string }}
 */
export function extractPageImages(doc, baseUrl) {
  const images = []
  const push = (source, ref) => {
    if (!ref?.url || ref.url.startsWith('data:')) return
    images.push({ ...ref, source, url: resolveUrl(ref.url, baseUrl) })
  }

  // og:image:width / :height describe the og:image before them. The caller merges repeats.
  let og
  for (const el of doc.querySelectorAll('meta[property][content]')) {
    const property = (el.getAttribute('property') ?? '').toLowerCase()
    const content = text(el.getAttribute('content'))
    if (!content) continue
    if (property === 'og:image' || property === 'og:image:url' || property === 'og:image:secure_url') {
      push('og:image', { url: content })
      og = images[images.length - 1]
    } else if (og && property === 'og:image:width') {
      og.width = positiveInt(content)
    } else if (og && property === 'og:image:height') {
      og.height = positiveInt(content)
    }
  }

  for (const el of doc.querySelectorAll('meta[content]')) {
    const key = (el.getAttribute('name') ?? el.getAttribute('property') ?? '').toLowerCase()
    if (key === 'twitter:image' || key === 'twitter:image:src') {
      push('twitter:image', { url: text(el.getAttribute('content')) })
    }
  }

  for (const script of doc.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const refs = []
      jsonLdImages(JSON.parse(script.textContent ?? ''), refs)
      for (const ref of refs) push('json-ld', ref)
    } catch {
      // skip invalid JSON
    }
  }

  for (const el of doc.querySelectorAll('link[rel][href]')) {
    const rels = (el.getAttribute('rel') ?? '').toLowerCase().split(/\s+/)
    const rel = rels.find((r) => PAGE_ICON_RELS.has(r))
    if (!rel) continue
    const ref = { url: text(el.getAttribute('href')) }
    const sizes = text(el.getAttribute('sizes'))
    if (sizes) ref.sizes = sizes
    push(rel === 'fluid-icon' ? 'fluid-icon' : 'apple-touch-icon', ref)
  }

  for (const el of doc.querySelectorAll('body img[src]')) {
    const ref = { url: text(el.getAttribute('src')) }
    const width = positiveInt(el.getAttribute('width'))
    const height = positiveInt(el.getAttribute('height'))
    if (width) ref.width = width
    if (height) ref.height = height
    push('body', ref)
  }

  const manifest = text(doc.querySelector('link[rel~="manifest"][href]')?.getAttribute('href'))
  return { images, manifestUrl: manifest ? resolveUrl(manifest, baseUrl) : undefined }
}

function escapeHtmlText(text) {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/**
 * When Readability finds no body, only JSON-LD `articleBody` counts as real content.
 * Meta / og descriptions are a truncated dek — never treat them as extracted HTML.
 */
function fallbackHtmlFromArticleBody(jsonLd) {
  const body = text(jsonLd?.articleBody)
  if (!body) return null
  const paragraphs = body
    .split(/\n+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => `<p>${escapeHtmlText(line)}</p>`)
  return paragraphs.length > 0 ? paragraphs.join('') : null
}

function extractFailure(metadata) {
  const err = new Error('Could not extract article content')
  err.statusCode = 422
  // The page's own facts still stand when its body can't be read (portfolio resolve).
  err.metadata = metadata
  return err
}

/**
 * What the page says about itself. Run before Readability mutates the DOM. The title and image
 * follow pageFacts.js, as `/inspect`'s do.
 */
export function extractPageMetadata(doc, baseUrl) {
  const nodes = jsonLdNodes(doc)
  const node = postNode(nodes)
  const { icons, manifestUrl } = extractPageIcons(doc, baseUrl)
  return {
    title: titleOf(doc, node) ?? undefined,
    summary:
      meta(doc, 'og:description', 'property') ??
      meta(doc, 'twitter:description', 'name') ??
      meta(doc, 'description', 'name') ??
      text(articleNode(nodes)?.description) ??
      undefined,
    featuredImageUrl: imageOf(doc, node, baseUrl) ?? undefined,
    // Outlet is og:site_name, else the caller uses the domain (0197). A JSON-LD publisher is
    // often the owner rather than the outlet (Wikipedia's is the Wikimedia Foundation).
    siteName: meta(doc, 'og:site_name', 'property') ?? undefined,
    datePublished: extractDatePublished(doc),
    // What tells a page to visit from one to read (permapress 0210); the caller decides.
    ogType: meta(doc, 'og:type', 'property') ?? undefined,
    jsonLdTypes: extractJsonLdTypes(doc),
    icons,
    manifestUrl,
  }
}

/**
 * The date a page says it was published (0197): `article:published_time`, then JSON-LD
 * `datePublished`, then the first `<time datetime>`. Returned as the page wrote it, only when it
 * parses as a date.
 */
export function extractDatePublished(doc) {
  const candidates = [
    meta(doc, 'article:published_time', 'property'),
    meta(doc, 'article:published_time', 'name'),
    text(articleNode(jsonLdNodes(doc))?.datePublished),
    text(doc.querySelector('time[datetime]')?.getAttribute('datetime')),
  ]
  return candidates.find((value) => value && !Number.isNaN(Date.parse(value)))
}

function flattenReadabilityContent(htmlContent, documentImpl) {
  const wrap = `<!DOCTYPE html><html><body>${htmlContent}</body></html>`
  const doc = new JSDOM(wrap).window.document
  const body = doc.body
  if (!body) return ''

  const parts = []

  const flattenElement = (element) => {
    for (const child of Array.from(element.childNodes)) {
      if (child.nodeType === documentImpl.ELEMENT_NODE) {
        const el = child
        if (FLATTEN_WRAPPER_TAGS.has(el.tagName)) {
          flattenElement(el)
        } else {
          parts.push(el.outerHTML)
        }
      } else if (child.nodeType === documentImpl.TEXT_NODE) {
        const text = child.textContent
        if (text) parts.push(text)
      }
    }
  }

  flattenElement(body)
  return parts.join('')
}

/**
 * Rewrites relative URLs against the page's URL, or its own `<base href>`, as a browser resolves
 * them on the page.
 */
function populateRelativeUrls(pageUrl, html) {
  const dom = new JSDOM(html)
  const doc = dom.window.document
  const baseHref = doc.querySelector('base[href]')?.getAttribute('href')
  const baseUrl = baseHref ? resolveUrl(baseHref, pageUrl) : pageUrl

  for (const sel of ['a[href]', 'img[src]', 'link[href]', 'script[src]']) {
    const attr = sel.includes('href') ? 'href' : 'src'
    doc.querySelectorAll(sel).forEach((el) => {
      const val = el.getAttribute(attr)
      if (val && !/^https?:\/\//i.test(val) && !val.startsWith('data:')) {
        el.setAttribute(attr, resolveUrl(val, baseUrl))
      }
    })
  }

  return doc.documentElement.outerHTML
}

/**
 * Port of getProcessedHtml + relative URL absolutization.
 *
 * @param {string} rawHtml
 * @param {string} url
 * @returns {{ processedHtml: string, metadata: { title?: string, summary?: string, featuredImageUrl?: string, siteName?: string, datePublished?: string, ogType?: string, jsonLdTypes: string[], icons: Array<{ url: string, sizes?: string }>, manifestUrl?: string } }}
 */
/** The block of the article with the most paragraphs: the post's text. */
function textBlockOf(article) {
  let block = null
  let most = 0
  for (const el of article.querySelectorAll('*')) {
    const n = [...el.children].filter((c) => c.tagName === 'P').length
    if (n > most) {
      most = n
      block = el
    }
  }
  return block
}

/**
 * `<figure>`s in the page's one `<article>` outside its text block, as clean markup,
 * split by whether they come before or after it. A figure keeps its caption when it
 * has one; one without stays `<figure><img></figure>`.
 */
function strayFigures(doc, Node) {
  const none = { before: [], after: [] }
  const articles = doc.querySelectorAll('article')
  if (articles.length !== 1) return none
  const block = textBlockOf(articles[0])
  if (!block) return none
  const out = { before: [], after: [] }
  for (const figure of articles[0].querySelectorAll('figure')) {
    if (block.contains(figure) || figure.contains(block)) continue
    const img = figure.querySelector('img[src]')
    const src = img?.src
    if (!src || !/^https?:/i.test(src)) continue
    const caption = figure.querySelector('figcaption')?.textContent?.trim()
    const html = `<figure><img src="${escapeHtmlText(src)}" alt="${escapeHtmlText(img.getAttribute('alt') ?? '')}">${
      caption ? `<figcaption>${escapeHtmlText(caption)}</figcaption>` : ''
    }</figure>`
    const before = block.compareDocumentPosition(figure) & Node.DOCUMENT_POSITION_PRECEDING
    out[before ? 'before' : 'after'].push({ src, html })
  }
  return out
}

function withStrayFigures(html, stray) {
  const missing = (f) => !html.includes(f.src) && !html.includes(escapeHtmlText(f.src))
  const before = stray.before.filter(missing).map((f) => f.html)
  const after = stray.after.filter(missing).map((f) => f.html)
  return [...before, html, ...after].join('')
}

export function processHtml(rawHtml, url) {
  const htmlWithUrls = populateRelativeUrls(url, rawHtml)

  const dom = new JSDOM(htmlWithUrls, { url })
  const doc = dom.window.document
  const { Node } = dom.window

  const metadata = extractPageMetadata(doc, url)
  // Capture JSON-LD before Readability mutates / strips the DOM.
  const jsonLd = articleNode(jsonLdNodes(doc))
  // And the article's figures that sit outside its text block, which Readability drops.
  const stray = strayFigures(doc, Node)

  doc.querySelectorAll('aside').forEach((aside) => {
    const block = doc.createElement('blockquote')
    block.innerHTML = aside.innerHTML
    aside.parentNode?.replaceChild(block, aside)
  })

  const article = new Readability(doc, {
    debug: false,
    nbTopCandidates: 10,
  }).parse()

  if (!article?.content) {
    const fallback = fallbackHtmlFromArticleBody(jsonLd)
    if (fallback) {
      return { processedHtml: fallback, metadata }
    }
    throw extractFailure(metadata)
  }

  if (!metadata.title && article.title) {
    metadata.title = article.title.trim()
  }
  if (!metadata.summary && article.excerpt) {
    metadata.summary = article.excerpt.trim()
  }

  const flattened = flattenReadabilityContent(article.content, Node).trim()
  const processedHtml = flattened ? withStrayFigures(flattened, stray) : ''
  if (!processedHtml) {
    const fallback = fallbackHtmlFromArticleBody(jsonLd)
    if (fallback) {
      return { processedHtml: fallback, metadata }
    }
    throw extractFailure(metadata)
  }

  return { processedHtml, metadata }
}
