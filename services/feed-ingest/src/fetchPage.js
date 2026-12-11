import { assertSafeHttpUrl, discardBody, readBodyLimited, safeFetch } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 25_000
const DEFAULT_MAX_BYTES = 5 * 1024 * 1024
const UA = 'PermapressFeedExtract/1.0 (+https://permapress.xyz)'

/**
 * Fetch HTML for article extract. Follows redirects; every connection, each hop's
 * included, goes through the public-only connector in ssrf.js.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number, maxBytes?: number }} [opts]
 * @returns {Promise<{ html: string, finalUrl: string }>}
 */
export async function fetchPage(url, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES
  let current = assertSafeHttpUrl(url)

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)

  try {
    // Manual redirect loop so each hop's scheme and host are checked before connecting.
    for (let hop = 0; hop < 8; hop++) {
      const res = await safeFetch(current.href, {
        method: 'GET',
        redirect: 'manual',
        signal: controller.signal,
        headers: {
          Accept:
            'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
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
        // Tells a page that is gone (404/410) from one we may not read (portfolio resolve).
        err.upstreamStatus = res.status
        await discardBody(res)
        throw err
      }

      const buf = await readBodyLimited(res, maxBytes, 'Page exceeds size limit')
      const html = new TextDecoder('utf-8').decode(buf)
      return { html, finalUrl: current.href }
    }

    const err = new Error('Too many redirects')
    err.statusCode = 502
    throw err
  } catch (err) {
    if (err?.name === 'AbortError') {
      const timeoutErr = new Error('Page fetch timed out')
      timeoutErr.statusCode = 504
      throw timeoutErr
    }
    throw err
  } finally {
    clearTimeout(timer)
  }
}
