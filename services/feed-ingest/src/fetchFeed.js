/**
 * `/fetch-feed`: an owner's RSS or Atom feed, for preview, polling, Turn on and Run test.
 * Reads it through the public-only connector in ssrf.js, each redirect hop included.
 */
import { fetchUpstream, withTimeout } from './fetchPage.js'
import { discardBody, readBodyLimited } from './ssrf.js'

const FEED_UA = 'PermaPressFeedBot/1.0 (+https://permapress.xyz)'
const FEED_ACCEPT = 'application/rss+xml, application/atom+xml, application/xml, text/xml, */*'
/** Under Django's 30 s, so Django hears this timeout rather than its own. */
const TIMEOUT_MS = 25_000
/** Larger than a page's 5 MB: a feed can carry every post's full text. */
const MAX_BYTES = 20 * 1024 * 1024

/** The charset the response names, or UTF-8 when it names none or one we don't know. */
function decoderFor(contentType) {
  const charset = /;\s*charset\s*=\s*"?([^\s;"]+)/i.exec(contentType ?? '')?.[1]
  try {
    return new TextDecoder(charset ?? 'utf-8')
  } catch {
    return new TextDecoder('utf-8')
  }
}

/**
 * Throws a 400 for a refused URL, 413 past `maxBytes`, 504 past `timeoutMs`, and a 502 with
 * `upstreamStatus` when the feed's host answers with an error.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number, maxBytes?: number }} [opts]
 * @returns {Promise<{ xml: string, finalUrl: string }>}
 */
export async function fetchFeed(url, opts = {}) {
  return withTimeout(opts.timeoutMs ?? TIMEOUT_MS, 'Feed fetch timed out', async (signal) => {
    const { res, finalUrl } = await fetchUpstream(url, {
      accept: FEED_ACCEPT,
      userAgent: FEED_UA,
      signal,
    })
    if (!res.ok) {
      await discardBody(res)
      const err = new Error(`Upstream fetch failed (${res.status})`)
      err.statusCode = 502
      err.upstreamStatus = res.status
      throw err
    }
    const buf = await readBodyLimited(res, opts.maxBytes ?? MAX_BYTES, 'Feed exceeds size limit')
    return { xml: decoderFor(res.headers.get('content-type')).decode(buf), finalUrl }
  })
}
