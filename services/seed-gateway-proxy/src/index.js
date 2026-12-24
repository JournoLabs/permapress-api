/**
 * Path B — app-server Hyper gateway proxy for the browser SPA.
 *
 * Keep SEED_GATEWAY_HYPER_KEY on this process only (never VITE_*).
 * Prefer Node 20+ (not Bun) for Holepunch natives.
 *
 *   SEED_GATEWAY_HYPER_KEY=<z32> node src/index.js
 *
 * Local Docker Desktop: HyperDHT cannot holepunch from the Linux VM to a Mac-host
 * operator. Set SEED_GATEWAY_LOCAL_UPSTREAM=http://host.docker.internal:1980 to
 * forward Path B HTTP straight to the operator tunnel entrypoint (skip DHT).
 *
 * Docker Desktop drops the holepunch to the remote operator too, so on macOS `just up` runs this
 * same file on the Mac in hyper-dht mode (scripts/gateway-bridge.sh, :1986) and points the container
 * at it with SEED_GATEWAY_LOCAL_UPSTREAM=http://host.docker.internal:1986/api/seed-gateway.
 *
 * The operator's upload API wants a publish key (seed-protocol-server README, "Publish
 * authorization"). SEED_PUBLISH_API_KEY is our key from its SEED_PUBLISH_API_KEYS; this proxy
 * adds it to upload requests so it never ships in the SPA. Unset, uploads pass through as sent.
 *
 * The operator serves an upload only until it settles, so it answers `GET /raw/{id}` for an older
 * item with 404. The SPA asks us first for every body, so on that 404 we read the same path from
 * SEED_GATEWAY_PUBLIC_RAW_BASE (default https://arweave.net; `off` turns this off) and answer with
 * that. If the public gateway has nothing either, the client gets the operator's 404.
 */
import { createServer, request as httpRequest } from 'node:http'
import { createGatewayProxy, stripMountPath } from '@seedprotocol/gateway-hyper'
import { logErrorAnswers } from './errorLog.js'

const MOUNT_PATH = '/api/seed-gateway'
const DEFAULT_PORT = 1985
const FORWARD_TIMEOUT_MS = 8_000
// Uploads stream a whole data item through the tunnel; 8 s cuts them off.
const UPLOAD_TIMEOUT_MS = 120_000
const CORS_METHODS = 'GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS'
const CORS_HEADERS = 'Content-Type, Accept, Authorization, X-Requested-With'
const UPLOAD_PATH_PREFIX = `${MOUNT_PATH}/api/upload/`
// Node lowercases incoming header names; `@seedprotocol/publish` sends X-Seed-Publish-Authorization.
const PUBLISH_AUTHORIZATION_HEADER = 'x-seed-publish-authorization'
// An Arweave id is 43 base64url characters.
const RAW_PATH_RE = new RegExp(`^${MOUNT_PATH}/raw/[A-Za-z0-9_-]{43}$`)
const DEFAULT_PUBLIC_RAW_BASE = 'https://arweave.net'
// The public gateway's headers worth passing on; its CORS and hop-by-hop headers are not ours.
const PUBLIC_RAW_HEADERS = ['content-type', 'content-length', 'cache-control', 'etag', 'last-modified']

function trimEnv(value) {
  const trimmed = value?.trim()
  return trimmed || undefined
}

function parseCorsOrigins(raw) {
  if (!raw?.trim()) return []
  return raw
    .split(',')
    .map((origin) => origin.trim())
    .filter(Boolean)
}

const localUpstream = trimEnv(process.env.SEED_GATEWAY_LOCAL_UPSTREAM)?.replace(/\/$/, '')
const key = trimEnv(process.env.SEED_GATEWAY_HYPER_KEY)
const publishKey = trimEnv(process.env.SEED_PUBLISH_API_KEY)
if (!localUpstream && !key) {
  console.error(
    'Set SEED_GATEWAY_HYPER_KEY (operator z32) or SEED_GATEWAY_LOCAL_UPSTREAM before starting the proxy.',
  )
  process.exit(1)
}

const host = trimEnv(process.env.SEED_GATEWAY_PROXY_HOST) ?? '0.0.0.0'
const port = Number(trimEnv(process.env.SEED_GATEWAY_PROXY_PORT) || DEFAULT_PORT)
const storePath = trimEnv(process.env.SEED_GATEWAY_STORE_PATH)
const corsOrigins = parseCorsOrigins(process.env.SEED_GATEWAY_CORS_ORIGINS)
const allowAllCors = corsOrigins.includes('*')
const publicRawEnv = trimEnv(process.env.SEED_GATEWAY_PUBLIC_RAW_BASE)
const publicRawBase =
  publicRawEnv === 'off' ? undefined : (publicRawEnv ?? DEFAULT_PUBLIC_RAW_BASE).replace(/\/$/, '')

// gateway-hyper sends requests over one stream, one at a time, with no timeout (0.7.5
// `runOnTunnel`), and the operator serves them the same way. A request the operator never
// answers holds the stream, and every request after it waits behind it for good. Our timeout
// answers the client but can't cancel the request on the stream, so when the request at the
// front of the queue times out, the session is dropped and a new one opened.
function openSession() {
  return {
    proxy: createGatewayProxy({
      key,
      mountPath: MOUNT_PATH,
      storePath,
      eager: true,
    }),
    // In arrival order; a request leaves when the tunnel answers it, even after a timeout.
    pending: [],
  }
}

let session = localUpstream ? null : openSession()

function resetSession(stuck) {
  const old = session
  session = openSession()
  console.warn(
    `[seed-gateway-proxy] ${stuck.method} ${stuck.url} held the tunnel; opened a new session` +
      ` (${old.pending.length - 1} queued behind it time out)`,
  )
  old.proxy.close().catch((err) => {
    console.warn('[seed-gateway-proxy] error while closing the stuck session:', err)
  })
}

function applyCors(req, res) {
  const origin = req.headers.origin
  if (!origin) return false

  const allowed = allowAllCors || corsOrigins.includes(origin)
  if (!allowed) return false

  res.setHeader('Access-Control-Allow-Origin', allowAllCors ? '*' : origin)
  res.setHeader('Access-Control-Allow-Methods', CORS_METHODS)
  res.setHeader('Access-Control-Allow-Headers', CORS_HEADERS)
  res.setHeader('Access-Control-Max-Age', '86400')
  if (!allowAllCors) {
    res.setHeader('Vary', 'Origin')
  }
  return true
}

function handleLocalUpstream(req, res) {
  const forwardedPath = stripMountPath(req.url ?? '/', MOUNT_PATH)
  // The upstream keeps its own path: `:1980` (the operator's tunnel entrypoint) has none;
  // the bridge `just up` runs on a Mac serves the same mount, `…:1986/api/seed-gateway`.
  const upstream = new URL(`${localUpstream}/`)
  const target = new URL(
    `${upstream.pathname.replace(/\/$/, '')}${forwardedPath.startsWith('/') ? '' : '/'}${forwardedPath}`,
    upstream.origin,
  )

  const headers = { ...req.headers, host: target.host }
  delete headers['content-length']

  const upstreamReq = httpRequest(
    target,
    {
      method: req.method,
      headers,
    },
    (upstreamRes) => {
      if (res.headersSent) {
        // Already answered (timeout): drop the late response.
        upstreamRes.resume()
        return
      }
      res.writeHead(upstreamRes.statusCode ?? 502, upstreamRes.headers)
      upstreamRes.pipe(res)
    },
  )
  upstreamReq.on('error', (err) => {
    if (res.writableEnded) return // timed out and answered already
    if (!res.headersSent) {
      res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
    }
    res.end(`Gateway local upstream error: ${err.message}`)
  })
  req.pipe(upstreamReq)
  return upstreamReq
}

function forwardTimeoutMs(req, pathname) {
  const isUpload =
    req.method === 'POST' || req.method === 'PUT' || pathname.includes('/api/upload/')
  return isUpload ? UPLOAD_TIMEOUT_MS : FORWARD_TIMEOUT_MS
}

// A second writeHead throws ERR_HTTP_HEADERS_SENT, and uncaught it kills the process,
// taking the whole route down (Traefik then answers 404). Ignore it instead.
function guardLateHeaders(req, res) {
  const writeHead = res.writeHead.bind(res)
  res.writeHead = (...args) => {
    if (res.headersSent) {
      console.warn(`[seed-gateway-proxy] late response ignored: ${req.method} ${req.url}`)
      return res
    }
    return writeHead(...args)
  }
}

/** `GET {publicRawBase}/raw/{id}`; `null` on a network error, a timeout or a non-2xx answer. */
async function readPublicRaw(url) {
  const target = `${publicRawBase}${url.split('?', 1)[0].slice(MOUNT_PATH.length)}`
  try {
    const answer = await fetch(target, { signal: AbortSignal.timeout(FORWARD_TIMEOUT_MS) })
    if (!answer.ok) {
      console.warn(`[seed-gateway-proxy] ${target}: ${answer.status} after the operator's 404`)
      return null
    }
    const body = Buffer.from(await answer.arrayBuffer())
    const headers = { 'X-Seed-Gateway-Fallback': new URL(publicRawBase).host }
    for (const name of PUBLIC_RAW_HEADERS) {
      const value = answer.headers.get(name)
      if (value) headers[name] = value
    }
    // fetch decodes gzip, so the public gateway's length is not this body's.
    headers['content-length'] = String(body.length)
    return { status: answer.status, headers, body }
  } catch (err) {
    console.warn(`[seed-gateway-proxy] ${target} failed after the operator's 404: ${err.message}`)
    return null
  }
}

// Holds back a 404 from the operator on `GET /raw/{id}` and answers from the public gateway
// instead; the 404 goes out as sent only if that read fails too. Installed under the timeout's
// `res.end` wrapper, so the tunnel's answer still clears the timer and leaves the queue.
function fallThroughOnRawMiss(req, res) {
  const writeHead = res.writeHead.bind(res)
  const write = res.write.bind(res)
  const end = res.end.bind(res)
  let held = null

  res.writeHead = (...args) => {
    if (!held && !res.headersSent && args[0] === 404) {
      held = { args, chunks: [] }
      return res
    }
    return writeHead(...args)
  }
  res.write = (chunk, ...rest) => {
    if (!held) return write(chunk, ...rest)
    held.chunks.push(Buffer.from(chunk))
    return true
  }
  res.end = (...args) => {
    if (!held) return end(...args)
    const [chunk] = args
    if (chunk != null && typeof chunk !== 'function') held.chunks.push(Buffer.from(chunk))
    const miss = held
    void readPublicRaw(req.url ?? '/').then((found) => {
      if (found) {
        writeHead(found.status, found.headers)
        end(found.body)
      } else {
        writeHead(...miss.args)
        end(Buffer.concat(miss.chunks))
      }
    })
    return res
  }
}

const server = createServer((req, res) => {
  const url = req.url ?? '/'
  const pathname = url.split('?', 1)[0]

  if (req.method === 'OPTIONS') {
    if (applyCors(req, res)) {
      res.writeHead(204)
      res.end()
      return
    }
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' })
    res.end('CORS origin not allowed')
    return
  }

  applyCors(req, res)

  if (pathname === '/health' || pathname === '/healthz') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' })
    res.end(
      JSON.stringify({
        ok: true,
        mountPath: MOUNT_PATH,
        mode: localUpstream ? 'local-upstream' : 'hyper-dht',
      }),
    )
    return
  }

  if (pathname === MOUNT_PATH || pathname.startsWith(`${MOUNT_PATH}/`)) {
    guardLateHeaders(req, res)
    if (publicRawBase && req.method === 'GET' && RAW_PATH_RE.test(pathname)) {
      fallThroughOnRawMiss(req, res)
    }
    // Ours replaces whatever the client sent, so the operator meters every upload as PermaPress.
    if (publishKey && pathname.startsWith(UPLOAD_PATH_PREFIX)) {
      req.headers[PUBLISH_AUTHORIZATION_HEADER] = publishKey
    }
    let settled = false
    let upstreamReq = null
    const own = session
    const entry = { method: req.method, url: req.url }
    own?.pending.push(entry)
    const started = Date.now()
    const origEnd = res.end.bind(res)
    const timeoutMs = forwardTimeoutMs(req, pathname)
    const timer = setTimeout(() => {
      if (settled || res.headersSent) return
      settled = true
      upstreamReq?.destroy()
      console.warn(`[seed-gateway-proxy] timeout after ${timeoutMs} ms: ${req.method} ${req.url}`)
      res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
      origEnd('Gateway Hyper tunnel timeout')
      if (own && own === session && own.pending[0] === entry) resetSession(entry)
    }, timeoutMs)
    res.end = ((...args) => {
      // The response came back (late, if the timeout already answered).
      if (own) {
        const i = own.pending.indexOf(entry)
        if (i >= 0) own.pending.splice(i, 1)
      }
      if (settled) return res
      settled = true
      clearTimeout(timer)
      // logErrorAnswers logs the ones that fail.
      if (timeoutMs === UPLOAD_TIMEOUT_MS && (res.statusCode < 400 || res.statusCode === 404)) {
        console.log(
          `[seed-gateway-proxy] ${req.method} ${req.url}: ${res.statusCode} in ${Date.now() - started} ms`,
        )
      }
      return origEnd(...args)
    })
    logErrorAnswers(req, res)

    if (localUpstream) {
      upstreamReq = handleLocalUpstream(req, res)
    } else {
      own.proxy.handleNode(req, res)
    }
    return
  }

  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' })
  res.end(`Not found. Mount Path B traffic at ${MOUNT_PATH}`)
})

server.on('error', (err) => {
  console.error('[seed-gateway-proxy] listen error:', err)
  process.exit(1)
})

server.listen(port, host, () => {
  const mode = localUpstream ? `local-upstream → ${localUpstream}` : 'hyper-dht'
  console.log(`[seed-gateway-proxy] listening at http://${host}:${port}${MOUNT_PATH} (${mode})`)
  if (!publishKey) {
    console.warn(
      '[seed-gateway-proxy] SEED_PUBLISH_API_KEY is unset: uploads go without a publish key, and an operator with publish auth on answers 401.',
    )
  }
  console.log('[seed-gateway-proxy] leave this process running while the web app uses hybrid/hyper.')
})

const shutdown = async (signal) => {
  console.log(`[seed-gateway-proxy] ${signal}, closing…`)
  server.close()
  try {
    if (session) await session.proxy.close()
  } catch (err) {
    console.warn('[seed-gateway-proxy] error while closing tunnel:', err)
  }
  process.exit(0)
}

process.on('SIGINT', () => void shutdown('SIGINT'))
process.on('SIGTERM', () => void shutdown('SIGTERM'))
