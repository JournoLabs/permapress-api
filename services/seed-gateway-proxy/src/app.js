import { createServer } from 'node:http'
import { applyCors } from './cors.js'
import { logErrorAnswers } from './errorLog.js'
import { MOUNT_PATH } from './mount.js'
import { answerRawMiss, isRawRead } from './rawFallback.js'
import { UpstreamAnswer } from './upstreamAnswer.js'

const FORWARD_TIMEOUT_MS = 8_000
// Uploads stream a whole data item through the tunnel; 8 s cuts them off.
const UPLOAD_TIMEOUT_MS = 120_000
const UPLOAD_PATH_PREFIX = `${MOUNT_PATH}/api/upload/`
// Node lowercases incoming header names; `@seedprotocol/publish` sends X-Seed-Publish-Authorization.
const PUBLISH_AUTHORIZATION_HEADER = 'x-seed-publish-authorization'

const TEXT = { 'Content-Type': 'text/plain; charset=utf-8' }

function isUpload(req, pathname) {
  return req.method === 'POST' || req.method === 'PUT' || pathname.includes('/api/upload/')
}

/**
 * The proxy's HTTP server, not yet listening.
 *
 * `upstream` is `createTunnel` or `createLocalUpstream`. Without `publicRawBase` a raw 404 goes out
 * as it came; without `publishKey` uploads pass through as sent.
 */
export function createApp({
  upstream,
  corsOrigins = [],
  publishKey,
  publicRawBase,
  forwardTimeoutMs = FORWARD_TIMEOUT_MS,
  uploadTimeoutMs = UPLOAD_TIMEOUT_MS,
  maxRawBytes,
}) {
  function forward(req, res, pathname) {
    // Ours replaces whatever the client sent, so the operator meters every upload as PermaPress.
    if (publishKey && pathname.startsWith(UPLOAD_PATH_PREFIX)) {
      req.headers[PUBLISH_AUTHORIZATION_HEADER] = publishKey
    }
    const answerMiss =
      publicRawBase && isRawRead(req, pathname)
        ? (miss) =>
            void answerRawMiss(res, miss, publicRawBase, pathname, {
              timeoutMs: forwardTimeoutMs,
              maxBytes: maxRawBytes,
            })
        : undefined
    const answer = new UpstreamAnswer(req, res, answerMiss)

    const upload = isUpload(req, pathname)
    const timeoutMs = upload ? uploadTimeoutMs : forwardTimeoutMs
    const started = Date.now()
    const timer = setTimeout(() => {
      if (res.headersSent) return
      console.warn(`[seed-gateway-proxy] timeout after ${timeoutMs} ms: ${req.method} ${req.url}`)
      answer.timeOut('Gateway Hyper tunnel timeout')
    }, timeoutMs)
    answer.once('close', () => clearTimeout(timer))
    answer.once('answered', () => {
      clearTimeout(timer)
      const { statusCode, destroyed: timedOut } = answer
      // logErrorAnswers logs the ones that fail.
      if (upload && !timedOut && (statusCode < 400 || statusCode === 404)) {
        console.log(
          `[seed-gateway-proxy] ${req.method} ${req.url}: ${statusCode} in ${Date.now() - started} ms`,
        )
      }
    })
    logErrorAnswers(req, answer)
    upstream.forward(req, answer)
  }

  return createServer((req, res) => {
    const pathname = (req.url ?? '/').split('?', 1)[0]
    const corsAllowed = applyCors(corsOrigins, req, res)

    if (req.method === 'OPTIONS') {
      if (corsAllowed) res.writeHead(204).end()
      else res.writeHead(403, TEXT).end('CORS origin not allowed')
    } else if (pathname === '/health' || pathname === '/healthz') {
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
      res.end(JSON.stringify({ ok: true, mountPath: MOUNT_PATH, mode: upstream.mode }))
    } else if (pathname === MOUNT_PATH || pathname.startsWith(`${MOUNT_PATH}/`)) {
      forward(req, res, pathname)
    } else {
      res.writeHead(404, TEXT).end(`Not found. Mount Path B traffic at ${MOUNT_PATH}`)
    }
  })
}
