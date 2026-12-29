import { decodeBody } from './decodeBody.js'
import { assertSafeHttpUrl, discardBody, readBodyLimited, safeFetch } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 25_000
const DEFAULT_MAX_BYTES = 5 * 1024 * 1024
/** Sent for pages and the images in them. Sites may allow or block by either name. */
export const EXTRACT_UA = 'PermapressFeedExtract/1.0 (+https://permapress.xyz)'
/** Sent for probes and media files. */
export const RESOLVE_UA = 'PermapressFeedResolve/1.0 (+https://permapress.xyz)'
const HTML_ACCEPT = 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
const MAX_HOPS = 8

/**
 * Run `fn` with an abort signal that fires after `timeoutMs`. An abort becomes a 504
 * with `message`.
 *
 * @template T
 * @param {number} timeoutMs
 * @param {string} message
 * @param {(signal: AbortSignal) => Promise<T>} fn
 * @returns {Promise<T>}
 */
export async function withTimeout(timeoutMs, message, fn) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fn(controller.signal)
  } catch (err) {
    if (err?.name === 'AbortError') {
      const timeoutErr = new Error(message)
      timeoutErr.statusCode = 504
      throw timeoutErr
    }
    throw err
  } finally {
    clearTimeout(timer)
  }
}

/** A redirect that leads nowhere: a 502 that keeps the host's own 3xx and where it stopped. */
function deadRedirect(message, status, finalUrl) {
  const err = new Error(message)
  err.statusCode = 502
  err.redirect = { status, finalUrl }
  return err
}

/**
 * GET `url`, following redirects by hand so each hop's scheme and host are checked before
 * connecting; every connection goes through the public-only connector in ssrf.js. Returns the
 * first response that isn't a redirect, whatever its status, with its body unread.
 *
 * A redirect without `Location`, or more than MAX_HOPS of them, throws a 502 carrying
 * `redirect`: the last redirect's `status` and its URL as `finalUrl`.
 *
 * `request` makes one hop's request in place of the GET (classifyUrl's HEAD). It gets the hop's
 * checked URL and the init to pass to `safeFetch`.
 *
 * @param {string} url
 * @param {{ accept?: string, userAgent?: string, signal?: AbortSignal, request?: (href: string, init: RequestInit) => Promise<Response> }} [opts]
 * @returns {Promise<{ res: Response, finalUrl: string }>}
 */
export async function fetchUpstream(url, opts = {}) {
  const request = opts.request ?? safeFetch
  let current = assertSafeHttpUrl(url)
  let last
  for (let hop = 0; hop < MAX_HOPS; hop++) {
    const res = await request(current.href, {
      method: 'GET',
      redirect: 'manual',
      signal: opts.signal,
      headers: {
        Accept: opts.accept ?? HTML_ACCEPT,
        'User-Agent': opts.userAgent ?? EXTRACT_UA,
      },
    })
    if (res.status >= 300 && res.status < 400) {
      await discardBody(res)
      const loc = res.headers.get('location')
      if (!loc) throw deadRedirect('Redirect without Location', res.status, current.href)
      last = { status: res.status, finalUrl: current.href }
      current = assertSafeHttpUrl(new URL(loc, current).href)
      continue
    }
    return { res, finalUrl: current.href }
  }
  throw deadRedirect('Too many redirects', last.status, last.finalUrl)
}

/**
 * Fetch HTML for article extract. Follows redirects; every connection, each hop's
 * included, goes through the public-only connector in ssrf.js.
 *
 * A failed fetch throws a 502 carrying `upstreamStatus`, the `finalUrl` it reached and the
 * page's `retryAfter`. A redirect that leads nowhere is one, with its 3xx as `upstreamStatus`.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number, maxBytes?: number, userAgent?: string }} [opts]
 * @returns {Promise<{ html: string, finalUrl: string }>}
 */
export async function fetchPage(url, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES
  return withTimeout(timeoutMs, 'Page fetch timed out', async (signal) => {
    const { res, finalUrl } = await fetchUpstream(url, {
      signal,
      userAgent: opts.userAgent,
    }).catch((err) => {
      if (err?.redirect) {
        err.upstreamStatus = err.redirect.status
        err.finalUrl = err.redirect.finalUrl
      }
      throw err
    })
    if (!res.ok) {
      const err = new Error(`Upstream fetch failed (${res.status})`)
      err.statusCode = 502
      // Tells a page that is gone (404/410) from one we may not read (portfolio resolve).
      err.upstreamStatus = res.status
      err.finalUrl = finalUrl
      err.retryAfter = res.headers.get('retry-after')
      await discardBody(res)
      throw err
    }
    const buf = await readBodyLimited(res, maxBytes, 'Page exceeds size limit')
    return { html: decodeBody(buf, res.headers.get('content-type')), finalUrl }
  })
}
