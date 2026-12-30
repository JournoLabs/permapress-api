import { createServer } from 'node:http'
import { applyCors } from './cors.js'
import { logErrorAnswers } from './errorLog.js'
import { MOUNT_PATH, READER_MOUNT_PATH } from './mount.js'
import { answerRawMiss, isRawRead } from './rawFallback.js'
import { createReaderCheck } from './readerAccess.js'
import { publicRoute } from './routes.js'
import { UpstreamAnswer } from './upstreamAnswer.js'

const FORWARD_TIMEOUT_MS = 8_000
// Uploads stream a whole data item through the tunnel; 8 s cuts them off.
const UPLOAD_TIMEOUT_MS = 120_000
const UPLOAD_PATH_PREFIX = `${MOUNT_PATH}/api/upload/`
// Node lowercases incoming header names; `@seedprotocol/publish` sends X-Seed-Publish-Authorization.
const PUBLISH_AUTHORIZATION_HEADER = 'x-seed-publish-authorization'
// 101 MiB: Seed's 100 MiB publish and its framing.
const MAX_UPLOAD_BYTES = 101 * 1024 * 1024

const GATEWAY_LOST = new Set([502, 504])

const TEXT = { 'Content-Type': 'text/plain; charset=utf-8' }

/**
 * A GET or HEAD that brings a body. Both upstreams send the body on without its length, so whoever
 * reads it next takes it for another request, one that routes.js never saw.
 */
function isReadWithBody(req) {
  if (req.method !== 'GET' && req.method !== 'HEAD') return false
  return Number(req.headers['content-length'] ?? 0) !== 0 || 'transfer-encoding' in req.headers
}

function isUpload(req, pathname) {
  return req.method === 'POST' || req.method === 'PUT' || pathname.includes('/api/upload/')
}

/** Lets the browser keep a raw item: an id's bytes never change. Anything but a 200 goes out as it came. */
function keepForGood(res) {
  const writeHead = res.writeHead.bind(res)
  res.writeHead = (status, headers = {}) => {
    if (status !== 200) return writeHead(status, headers)
    const kept = { 'Cache-Control': 'public, max-age=31536000, immutable' }
    const vary = [res.getHeader('Vary')]
    for (const [name, value] of Object.entries(headers)) {
      if (name.toLowerCase() === 'vary') vary.push(value)
      else if (name.toLowerCase() !== 'cache-control') kept[name] = value
    }
    // Ours says Origin (cors.js), and the operator's own would replace it.
    const varies = vary.flat().filter(Boolean).join(', ')
    if (varies) kept.Vary = varies
    return writeHead(status, kept)
  }
}

/** The address Traefik saw: the last one it wrote. Any before it are the client's own claim. */
function clientIp(req) {
  const forwarded = String(req.headers['x-forwarded-for'] ?? '')
  return forwarded.split(',').at(-1).trim() || req.socket.remoteAddress || ''
}

/**
 * The proxy's HTTP server, not yet listening.
 *
 * `upstream` is `createTunnel` or `createLocalUpstream`. Without `publicRawBase` a raw 404 goes out
 * as it came; without `publishKey` uploads pass through as sent.
 *
 * With `meter` this is the public server: it forwards only the paths in routes.js, and an upload only
 * once `meter` has charged it. Without one it forwards everything, for our own containers.
 * `readerSecret` opens the Reader's path, for reads only.
 */
export function createApp({
  upstream,
  corsOrigins = [],
  publishKey,
  publicRawBase,
  forwardTimeoutMs = FORWARD_TIMEOUT_MS,
  uploadTimeoutMs = UPLOAD_TIMEOUT_MS,
  maxRawBytes,
  meter,
  readerSecret,
}) {
  const isReader = createReaderCheck(readerSecret)

  /** Sends an upload on once it's charged. Its body stays unread until then. */
  async function forwardCharged(req, res, pathname) {
    const refuse = (status, message) => res.writeHead(status, TEXT).end(message)
    // The operator inflates a compressed body, so its Content-Length isn't what gets stored.
    const encoding = req.headers['content-encoding'] ?? 'identity'
    if (encoding.trim().toLowerCase() !== 'identity') {
      return refuse(415, 'An upload must not be compressed')
    }
    const length = req.headers['content-length']
    if (length === undefined) return refuse(411, 'An upload must say its Content-Length')
    const bytes = Number(length)
    if (bytes > MAX_UPLOAD_BYTES) return refuse(413, 'The upload is too large')

    // The pass is ours, not the operator's.
    const pass = String(req.headers[PUBLISH_AUTHORIZATION_HEADER] ?? '')
    delete req.headers[PUBLISH_AUTHORIZATION_HEADER]
    let charge
    try {
      charge = await meter.reserve({ pass, bytes, ip: clientIp(req) })
    } catch (err) {
      console.error(`[seed-gateway-proxy] can't charge an upload: ${err.message}`)
      return refuse(503, 'Uploads are unavailable')
    }
    if (!charge.allow) return refuse(charge.status, 'This upload was refused')
    const settle = (stored) => {
      if (charge.chargeId) void meter.settle(charge.chargeId, stored)
    }
    if (res.destroyed) return settle(false) // the client left, and nothing was sent
    forward(req, res, pathname, settle)
  }

  function forward(req, res, pathname, settle) {
    // The Reader's secret is ours, not the operator's. It comes on the public path too, when `fetch`
    // follows a redirect there.
    if (isReader(req)) delete req.headers.authorization
    // Ours replaces whatever the client sent, so the operator meters every upload as PermaPress.
    if (publishKey && pathname.startsWith(UPLOAD_PATH_PREFIX)) {
      req.headers[PUBLISH_AUTHORIZATION_HEADER] = publishKey
    }
    const rawRead = isRawRead(req, pathname)
    if (rawRead) keepForGood(res)
    const answerMiss =
      publicRawBase && rawRead
        ? (miss) =>
            void answerRawMiss(res, miss, publicRawBase, pathname, {
              timeoutMs: forwardTimeoutMs,
              maxBytes: maxRawBytes,
            })
        : undefined
    const answer = new UpstreamAnswer(req, res, answerMiss)
    let keyRefused = false
    if (settle) {
      // To the app a 401 means the author's pass, which Django has just accepted. From the operator
      // it means our key.
      const writeHead = answer.writeHead.bind(answer)
      answer.writeHead = (status, headers) => {
        keyRefused = status === 401
        if (!keyRefused) return writeHead(status, headers)
        console.error('[seed-gateway-proxy] the operator refused SEED_PUBLISH_API_KEY')
        return writeHead(502, headers)
      }
    }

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
      // A timeout, a client that left or a connection lost on the way (502 and 504, which the tunnel
      // writes itself) says nothing about what the operator kept, so the charge stands.
      const unknown = timedOut || (GATEWAY_LOST.has(statusCode) && !keyRefused)
      if (!unknown) settle?.(statusCode >= 200 && statusCode < 300)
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

  function forwardForReader(req, res) {
    // Never a 404 for the secret: the Reader takes a 404 to mean there is no such item.
    if (!isReader(req)) return res.writeHead(401, TEXT).end('Unauthorized')
    const path = req.url.slice(READER_MOUNT_PATH.length)
    const pathname = path.split('?', 1)[0]
    if (req.method === 'POST' || publicRoute(req.method, pathname) !== 'read') {
      return res.writeHead(404, TEXT).end('Not found')
    }
    req.url = `${MOUNT_PATH}${path}`
    forward(req, res, `${MOUNT_PATH}${pathname}`)
  }

  return createServer((req, res) => {
    const pathname = (req.url ?? '/').split('?', 1)[0]
    const corsAllowed = applyCors(corsOrigins, req, res)

    if (req.method === 'OPTIONS') {
      if (corsAllowed) res.writeHead(204).end()
      else res.writeHead(403, TEXT).end('CORS origin not allowed')
    } else if (isReadWithBody(req)) {
      res.writeHead(400, TEXT).end('A read must not have a body')
    } else if (pathname === '/health' || pathname === '/healthz') {
      res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
      res.end(JSON.stringify({ ok: true, mountPath: MOUNT_PATH, mode: upstream.mode }))
    } else if (pathname === READER_MOUNT_PATH || pathname.startsWith(`${READER_MOUNT_PATH}/`)) {
      forwardForReader(req, res)
    } else if (pathname === MOUNT_PATH || pathname.startsWith(`${MOUNT_PATH}/`)) {
      const route = meter ? publicRoute(req.method, pathname.slice(MOUNT_PATH.length)) : 'read'
      if (route === 'upload') void forwardCharged(req, res, pathname)
      else if (route) forward(req, res, pathname)
      else res.writeHead(404, TEXT).end('Not found')
    } else {
      res.writeHead(404, TEXT).end(`Not found. Mount Path B traffic at ${MOUNT_PATH}`)
    }
  })
}
