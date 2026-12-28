/**
 * The operator serves an upload only until it settles, so it answers `GET /raw/{id}` for an older
 * item with 404. The SPA asks us first for every body, so on that 404 we read the same path from
 * the public gateway and answer with that. If the public gateway has nothing either, the client
 * gets the operator's 404.
 */
import { MOUNT_PATH } from './mount.js'

// An Arweave id is 43 base64url characters.
const RAW_PATH_RE = new RegExp(`^${MOUNT_PATH}/raw/[A-Za-z0-9_-]{43}$`)
// The public gateway's headers worth passing on; its CORS and hop-by-hop headers are not ours.
const PASSED_HEADERS = ['content-type', 'cache-control', 'etag', 'last-modified']

/**
 * The largest body read from the public gateway, held in memory until it is whole. It is
 * gateway-hyper's own limit on an answer, so an item is served or not whichever gateway has it. The
 * largest files the app and Auto-publish take are 10 MiB and 25 MiB.
 */
export const MAX_RAW_BYTES = 64 * 1024 * 1024

export function isRawRead(req, pathname) {
  return req.method === 'GET' && RAW_PATH_RE.test(pathname)
}

/**
 * The body's chunks. Past `maxBytes` it throws, which closes the connection: at once when
 * Content-Length already says so, otherwise at the chunk that passes the limit.
 */
async function readChunks(answer, maxBytes) {
  const tooLarge = () => new Error(`the body is larger than ${maxBytes} bytes`)
  if (Number(answer.headers.get('content-length')) > maxBytes) {
    await answer.body?.cancel()
    throw tooLarge()
  }
  const chunks = []
  let length = 0
  for await (const chunk of answer.body ?? []) {
    length += chunk.byteLength
    if (length > maxBytes) throw tooLarge()
    chunks.push(chunk)
  }
  return { chunks, length }
}

/**
 * `GET {publicRawBase}/raw/{id}`; `null` on a network error, a timeout, a non-2xx answer or a body
 * past `maxBytes`.
 */
async function readPublicRaw(publicRawBase, pathname, { timeoutMs, maxBytes = MAX_RAW_BYTES }) {
  const target = `${publicRawBase}${pathname.slice(MOUNT_PATH.length)}`
  try {
    const answer = await fetch(target, { signal: AbortSignal.timeout(timeoutMs) })
    if (!answer.ok) {
      console.warn(`[seed-gateway-proxy] ${target}: ${answer.status} after the operator's 404`)
      return null
    }
    const { chunks, length } = await readChunks(answer, maxBytes)
    const headers = { 'X-Seed-Gateway-Fallback': new URL(publicRawBase).host }
    for (const name of PASSED_HEADERS) {
      const value = answer.headers.get(name)
      if (value) headers[name] = value
    }
    // fetch decodes gzip, so the public gateway's length is not this body's.
    headers['content-length'] = String(length)
    return { status: answer.status, headers, chunks }
  } catch (err) {
    console.warn(`[seed-gateway-proxy] ${target} failed after the operator's 404: ${err.message}`)
    return null
  }
}

/** Answers a raw read from the public gateway, or with `miss`, the operator's 404, as it came. */
export async function answerRawMiss(res, miss, publicRawBase, pathname, options) {
  const { status, headers, chunks } =
    (await readPublicRaw(publicRawBase, pathname, options)) ?? miss
  res.writeHead(status, headers)
  for (const chunk of chunks) res.write(chunk)
  res.end()
}
