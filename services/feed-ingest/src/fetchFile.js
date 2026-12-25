import { RESOLVE_UA, fetchUpstream, withTimeout } from './fetchPage.js'
import { discardBody, readBodyKeeping } from './ssrf.js'

const DEFAULT_TIMEOUT_MS = 60_000
const DEFAULT_MAX_BYTES = 25 * 1024 * 1024

/**
 * Fetch a media file (image/audio/video) as bytes. Every connection, each redirect
 * hop's included, goes through the public-only connector in ssrf.js. A file over `maxBytes`
 * is a 413; one over `keepBytes` comes back with `bytes` null and its size.
 *
 * @param {string} url
 * @param {{ timeoutMs?: number, maxBytes?: number, keepBytes?: number }} [opts]
 * @returns {Promise<{ bytes: Buffer | null, byteLength: number, contentType: string, finalUrl: string }>}
 */
export async function fetchFile(url, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS
  const maxBytes = opts.maxBytes ?? DEFAULT_MAX_BYTES
  const keepBytes = opts.keepBytes ?? maxBytes
  return withTimeout(timeoutMs, 'File fetch timed out', async (signal) => {
    const { res, finalUrl } = await fetchUpstream(url, {
      accept: '*/*',
      userAgent: RESOLVE_UA,
      signal,
    })
    if (!res.ok) {
      const err = new Error(`Upstream fetch failed (${res.status})`)
      err.statusCode = 502
      err.upstreamStatus = res.status
      await discardBody(res)
      throw err
    }
    const { bytes, byteLength } = await readBodyKeeping(
      res,
      { maxBytes, keepBytes },
      'File exceeds size limit',
    )
    const contentType =
      (res.headers.get('content-type') || 'application/octet-stream').split(';')[0].trim() ||
      'application/octet-stream'
    return { bytes, byteLength, contentType, finalUrl }
  })
}
