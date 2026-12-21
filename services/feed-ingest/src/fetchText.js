/**
 * Re-publish reads (archive migration): `/fetch-text` for robots.txt, sitemaps, feeds and
 * archive JSON, and `/inspect` for a post page. Any upstream status is an answer, not an
 * error, so Django can honour Retry-After and back off; only a refused URL (400), a body
 * past 5 MB (413) and a fetch past 20 s (504) are errors.
 */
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
    const { res, finalUrl } = await fetchUpstream(url, {
      accept: opts.accept || '*/*',
      userAgent: ARCHIVE_UA,
      signal,
    })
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
    answer.body = new TextDecoder('utf-8').decode(buf)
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
