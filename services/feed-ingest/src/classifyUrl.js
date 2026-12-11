import { assertSafeHttpUrl, discardBody, safeFetch } from './ssrf.js'

const UA = 'PermapressFeedResolve/1.0 (+https://permapress.xyz)'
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

/**
 * HEAD (Range GET fallback) to classify a remote URL. Does not download the body.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number }} [opts]
 * @returns {Promise<{ class: string, contentType: string, finalUrl: string, status?: number, error?: string }>}
 */
export async function classifyUrl(url, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  let current = assertSafeHttpUrl(url)

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  const headers = {
    'User-Agent': UA,
    Accept: '*/*',
  }

  try {
    for (let hop = 0; hop < 8; hop++) {
      let res = await safeFetch(current.href, {
        method: 'HEAD',
        redirect: 'manual',
        signal: controller.signal,
        headers,
      })

      if (res.status === 405 || res.status === 501) {
        await discardBody(res)
        res = await safeFetch(current.href, {
          method: 'GET',
          redirect: 'manual',
          signal: controller.signal,
          headers: {
            ...headers,
            Range: 'bytes=0-0',
          },
        })
      }

      if (res.status >= 300 && res.status < 400) {
        await discardBody(res)
        const loc = res.headers.get('location')
        if (!loc) {
          return {
            class: 'unknown',
            contentType: '',
            finalUrl: current.href,
            error: 'Redirect without Location',
          }
        }
        current = assertSafeHttpUrl(new URL(loc, current).href)
        continue
      }

      if (!res.ok && res.status !== 206) {
        await discardBody(res)
        return {
          class: 'unknown',
          contentType: res.headers.get('content-type') || '',
          finalUrl: current.href,
          status: res.status,
          error: `Upstream probe failed (${res.status})`,
        }
      }

      const contentType = res.headers.get('content-type') || ''
      // A server may ignore Range and send the whole file; don't read it.
      await discardBody(res)

      return {
        class: classFromContentType(contentType, current.href),
        contentType: contentType.split(';')[0].trim(),
        finalUrl: current.href,
      }
    }

    return {
      class: 'unknown',
      contentType: '',
      finalUrl: current.href,
      error: 'Too many redirects',
    }
  } catch (err) {
    if (err?.name === 'AbortError') {
      return {
        class: 'unknown',
        contentType: '',
        finalUrl: current.href,
        error: 'URL probe timed out',
      }
    }
    const message = err instanceof Error ? err.message : String(err)
    return {
      class: 'unknown',
      contentType: '',
      finalUrl: current.href,
      error: message,
    }
  } finally {
    clearTimeout(timer)
  }
}
