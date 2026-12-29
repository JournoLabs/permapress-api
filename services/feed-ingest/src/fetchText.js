/**
 * Re-publish reads (archive migration): `/fetch-text` for robots.txt, sitemaps, feeds and
 * archive JSON, and `/inspect` for a post page. Any upstream status is an answer, not an
 * error, so Django can honour Retry-After and back off. That includes a redirect that leads
 * nowhere (no `Location`, or more than 8 hops), answered as the last redirect's 3xx, which
 * Django doesn't retry. The errors are a refused URL (400), a body past 5 MB (413), a host
 * that can't be reached (502: DNS, connection or TLS) and a fetch past 20 s (504).
 */
import { decodeBody } from './decodeBody.js'
import { fetchUpstream, withTimeout } from './fetchPage.js'
import { inspectHtml } from './inspectPage.js'
import { discardBody, readBodyLimited } from './ssrf.js'

/** robots.txt rules match this by its token, `PermaPressArchive`. */
export const ARCHIVE_UA = 'PermaPressArchive/1 (+https://permapress.xyz)'

const TIMEOUT_MS = 20_000
const MAX_BYTES = 5 * 1024 * 1024
const HTML_ACCEPT = 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8'

/**
 * @param {string} url
 * @param {{ accept?: string }} [opts]
 * @returns {Promise<{ status: number, finalUrl: string, contentType: string | null, retryAfter: string | null, body: string }>}
 */
export async function fetchText(url, opts = {}) {
  return withTimeout(TIMEOUT_MS, 'Fetch timed out', async (signal) => {
    const { res, status, finalUrl } = await fetchUpstream(url, {
      accept: opts.accept || '*/*',
      userAgent: ARCHIVE_UA,
      signal,
    }).catch((err) => {
      if (err?.redirect) return err.redirect
      throw err
    })
    if (!res) return { status, finalUrl, contentType: null, retryAfter: null, body: '' }
    const answer = {
      status: res.status,
      finalUrl,
      contentType: res.headers.get('content-type'),
      retryAfter: res.headers.get('retry-after'),
      body: '',
    }
    if (!res.ok) {
      await discardBody(res)
      return answer
    }
    const buf = await readBodyLimited(res, MAX_BYTES, 'Response exceeds size limit')
    answer.body = decodeBody(buf, answer.contentType)
    return answer
  })
}

/**
 * @param {string} url
 * @returns {Promise<{ status: number, finalUrl: string, retryAfter: string | null, page: ReturnType<typeof inspectHtml> | null }>}
 */
export async function inspectUrl(url) {
  const { status, finalUrl, retryAfter, body } = await fetchText(url, { accept: HTML_ACCEPT })
  const page = status >= 200 && status < 300 ? inspectHtml(body, finalUrl) : null
  return { status, finalUrl, retryAfter, page }
}
