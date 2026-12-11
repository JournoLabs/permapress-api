import { assertSafeHttpUrl, discardBody, readBodyLimited, safeFetch } from './ssrf.js'

const UA = 'PermapressFeedResolve/1.0 (+https://permapress.xyz)'
const DEFAULT_TIMEOUT_MS = 60_000
const DEFAULT_MAX_BYTES = 25 * 1024 * 1024

/**
 * Fetch a media file (image/audio/video) as bytes. Every connection, each redirect
 * hop's included, goes through the public-only connector in ssrf.js.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number, maxBytes?: number }} [opts]
 * @returns {Promise<{ bytes: Buffer, contentType: string, finalUrl: string }>}
 */
export async function fetchFile(url, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES
  let current = assertSafeHttpUrl(url)

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  try {
    for (let hop = 0; hop < 8; hop++) {
      const res = await safeFetch(current.href, {
        method: 'GET',
        redirect: 'manual',
        signal: controller.signal,
        headers: {
          Accept: '*/*',
          'User-Agent': UA,
        },
      })

      if (res.status >= 300 && res.status < 400) {
        await discardBody(res)
        const loc = res.headers.get('location')
        if (!loc) {
          const err = new Error('Redirect without Location')
          err.statusCode = 502
          throw err
        }
        current = assertSafeHttpUrl(new URL(loc, current).href)
        continue
      }

      if (!res.ok) {
        const err = new Error(`Upstream fetch failed (${res.status})`)
        err.statusCode = 502
        err.upstreamStatus = res.status
        await discardBody(res)
        throw err
      }

      const buf = await readBodyLimited(res, maxBytes, 'File exceeds size limit')

      const contentType =
        (res.headers.get('content-type') || 'application/octet-stream')
          .split(';')[0]
          .trim() || 'application/octet-stream'

      return { bytes: buf, contentType, finalUrl: current.href }
    }

    const err = new Error('Too many redirects')
    err.statusCode = 502
    throw err
  } catch (err) {
    if (err?.name === 'AbortError') {
      const timeoutErr = new Error('File fetch timed out')
      timeoutErr.statusCode = 504
      throw timeoutErr
    }
    throw err
  } finally {
    clearTimeout(timer)
  }
}
