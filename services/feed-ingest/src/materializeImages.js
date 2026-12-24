import { JSDOM } from 'jsdom'
import { discardBody, readBodyLimited, safeFetch } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 15_000
const DEFAULT_MAX_BYTES = 8 * 1024 * 1024
const UA = 'PermapressFeedExtract/1.0 (+https://permapress.xyz)'

function wrapHtml(html) {
  const t = html.trim()
  return t.startsWith('<') && !t.toLowerCase().startsWith('<!doctype')
    ? `<!DOCTYPE html><html><body>${html}</body></html>`
    : html
}

function mimeFromContentType(ct) {
  if (!ct) return 'image/jpeg'
  const main = ct.split(';')[0].trim().toLowerCase()
  if (main.startsWith('image/')) return main
  return 'image/jpeg'
}

async function fetchImageDataUrl(resolvedUrl, userAgent) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), DEFAULT_TIMEOUT_MS)
  try {
    // Followed redirects connect through the same public-only connector.
    const res = await safeFetch(resolvedUrl, {
      signal: controller.signal,
      headers: { Accept: 'image/*,*/*;q=0.8', 'User-Agent': userAgent },
      redirect: 'follow',
    })
    if (!res.ok) {
      await discardBody(res)
      throw new Error(`image ${res.status}`)
    }
    const buf = await readBodyLimited(res, DEFAULT_MAX_BYTES, 'image too large')
    const mime = mimeFromContentType(res.headers.get('content-type'))
    return `data:${mime};base64,${buf.toString('base64')}`
  } finally {
    clearTimeout(timer)
  }
}

/**
 * Best-effort rewrite remote img[src] to data URLs. Failures keep original src.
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
      const dataUrl = await fetchImageDataUrl(resolved, opts.userAgent ?? UA)
      img.setAttribute('src', dataUrl)
    } catch {
      // Keep original src
    }
  }

  return body.innerHTML
}
