import { RESOLVE_UA, fetchUpstream, withTimeout } from './fetchPage.js'
import { assertSafeHttpUrl, discardBody, safeFetch } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 15_000

/**
 * @param {string} contentType
 * @param {string} [url]
 * @returns {'html' | 'image' | 'audio' | 'video' | 'unknown'}
 */
export function classFromContentType(contentType, url = '') {
  const ct = String(contentType ?? '')
    .split(';')[0]
    .trim()
    .toLowerCase()
  if (ct.startsWith('text/html') || ct === 'application/xhtml+xml') return 'html'
  if (ct.startsWith('image/')) return 'image'
  if (ct.startsWith('audio/')) return 'audio'
  if (ct.startsWith('video/')) return 'video'

  if (!ct || ct === 'application/octet-stream') {
    const path = (() => {
      try {
        return new URL(url).pathname.toLowerCase()
      } catch {
        return ''
      }
    })()
    if (/\.(html?|xhtml)$/i.test(path)) return 'html'
    if (/\.(avif|bmp|gif|jpe?g|png|svg|webp)$/i.test(path)) return 'image'
    if (/\.(aac|flac|m4a|mp3|oga|ogg|opus|wav)$/i.test(path)) return 'audio'
    if (/\.(m4v|mov|mp4|webm)$/i.test(path)) return 'video'
  }
  return 'unknown'
}

/** HEAD, or a GET for one byte where the server refuses HEAD. */
async function probe(href, init) {
  const res = await safeFetch(href, { ...init, method: 'HEAD' })
  if (res.status !== 405 && res.status !== 501) return res
  await discardBody(res)
  return safeFetch(href, { ...init, headers: { ...init.headers, Range: 'bytes=0-0' } })
}

/**
 * HEAD (Range GET fallback) to classify a remote URL. Does not download the body. Throws only
 * when `url` itself is refused; any later failure is class `unknown` with the reason in `error`
 * and the last URL asked in `finalUrl`.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number }} [opts]
 * @returns {Promise<{ class: string, contentType: string, finalUrl: string, status?: number, error?: string }>}
 */
export async function classifyUrl(url, opts = {}) {
  let asked = assertSafeHttpUrl(url).href
  const request = (href, init) => {
    asked = href
    return probe(href, init)
  }
  try {
    const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
    return await withTimeout(timeoutMs, 'URL probe timed out', async (signal) => {
      const { res, finalUrl } = await fetchUpstream(url, {
        accept: '*/*',
        userAgent: RESOLVE_UA,
        signal,
        request,
      })
      const contentType = res.headers.get('content-type') || ''
      // A server may ignore Range and send the whole file; don't read it.
      await discardBody(res)
      if (!res.ok) {
        return {
          class: 'unknown',
          contentType,
          finalUrl,
          status: res.status,
          error: `Upstream probe failed (${res.status})`,
        }
      }
      return {
        class: classFromContentType(contentType, finalUrl),
        contentType: contentType.split(';')[0].trim(),
        finalUrl,
      }
    })
  } catch (err) {
    return {
      class: 'unknown',
      contentType: '',
      finalUrl: asked,
      error: err instanceof Error ? err.message : String(err),
    }
  }
}
