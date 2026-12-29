import { JSDOM } from 'jsdom'
import { EXTRACT_UA, withTimeout } from './fetchPage.js'
import { discardBody, readBodyLimited, safeFetch } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 15_000
const DEFAULT_MAX_BYTES = 8 * 1024 * 1024

function wrapHtml(html) {
  const t = html.trim()
  return t.startsWith('<') && !t.toLowerCase().startsWith('<!doctype')
    ? `<!DOCTYPE html><html><body>${html}</body></html>`
    : html
}

/** Types a host sends when it doesn't know a file's type. */
const GENERIC_TYPES = new Set(['', 'application/octet-stream', 'binary/octet-stream'])

/** The image's type, or JPEG when the host doesn't name one. Throws for any other type. */
function imageMime(contentType) {
  const type = (contentType ?? '').split(';')[0].trim().toLowerCase()
  if (type.startsWith('image/')) return type
  if (GENERIC_TYPES.has(type)) return 'image/jpeg'
  throw new Error(`Not an image (${type})`)
}

async function fetchImageDataUrl(resolvedUrl, userAgent) {
  return withTimeout(DEFAULT_TIMEOUT_MS, 'Image fetch timed out', async (signal) => {
    // Followed redirects connect through the same public-only connector.
    const res = await safeFetch(resolvedUrl, {
      signal,
      headers: { Accept: 'image/*,*/*;q=0.8', 'User-Agent': userAgent },
      redirect: 'follow',
    })
    let mime
    try {
      if (!res.ok) throw new Error(`image ${res.status}`)
      mime = imageMime(res.headers.get('content-type'))
    } catch (err) {
      await discardBody(res)
      throw err
    }
    const buf = await readBodyLimited(res, DEFAULT_MAX_BYTES, 'image too large')
    return `data:${mime};base64,${buf.toString('base64')}`
  })
}

/** Browsers choose srcset and a picture's sources over src, so the stored copy must be the only one. */
function inlineImage(img, dataUrl) {
  img.setAttribute('src', dataUrl)
  img.removeAttribute('srcset')
  img.removeAttribute('sizes')
  const parent = img.parentElement
  if (parent?.tagName !== 'PICTURE') return
  for (const child of Array.from(parent.children)) {
    if (child.tagName === 'SOURCE') child.remove()
  }
}

/**
 * Best-effort rewrite remote img[src] to data URLs. An image that can't be fetched, or an
 * answer that isn't an image, keeps its original addresses.
 *
 * @param {string} html
 * @param {string} baseUrl
 * @param {{ userAgent?: string }} [opts]
 */
export async function materializeImages(html, baseUrl, opts = {}) {
  const dom = new JSDOM(wrapHtml(html))
  const body = dom.window.document.body
  if (!body) return html

  const imgs = Array.from(body.querySelectorAll('img[src]'))
  for (const img of imgs) {
    const src = img.getAttribute('src')
    if (!src || src.startsWith('data:') || src.startsWith('blob:')) continue
    try {
      const resolved = new URL(src, baseUrl).href
      const dataUrl = await fetchImageDataUrl(resolved, opts.userAgent ?? EXTRACT_UA)
      inlineImage(img, dataUrl)
    } catch {
      // Keep the original addresses
    }
  }

  return body.innerHTML
}
