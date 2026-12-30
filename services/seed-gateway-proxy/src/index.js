/**
 * Path B — app-server Hyper gateway proxy for the browser SPA.
 *
 * Keep SEED_GATEWAY_HYPER_KEY on this process only (never VITE_*).
 * Prefer Node 22.12+ (not Bun) for Holepunch natives.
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
 * SEED_GATEWAY_PUBLIC_RAW_BASE (default https://arweave.net; `off` turns it off) is where a raw item
 * the operator no longer holds is read from; see rawFallback.js.
 *
 * The public port charges each upload to the pass it came with, through Django (UPLOAD_METER_URL,
 * UPLOAD_METER_HOST, UPLOAD_METER_SECRET). Under NODE_ENV=production the process won't start without
 * them. SEED_GATEWAY_INTERNAL_PORT, when set, is a second port that charges nothing, for our own
 * containers: feed-publish has no pass. Traefik must never route to it.
 *
 * READER_GATEWAY_SECRET lets the Reader's servers read at /api/reader-gateway, under their own limits.
 * Unset, that path answers 401 and the Reader uses the public one.
 */
import { createGatewayProxy } from '@seedprotocol/gateway-hyper'
import { createApp } from './app.js'
import { parseCorsOrigins } from './cors.js'
import { trimEnv } from './http-util.js'
import { createLocalUpstream } from './localUpstream.js'
import { createMeter } from './meter.js'
import { MOUNT_PATH } from './mount.js'
import { createTunnel } from './tunnel.js'

const DEFAULT_PORT = 1985
// feed-publish can't see a connection close while it signs a large file, and sends the upload on the
// closed one. Node's 5 s is shorter than that; this outlasts its longest publish (285 s).
const KEEP_ALIVE_MS = 300_000
const DEFAULT_PUBLIC_RAW_BASE = 'https://arweave.net'

const localUpstream = trimEnv(process.env.SEED_GATEWAY_LOCAL_UPSTREAM)?.replace(/\/$/, '')
const key = trimEnv(process.env.SEED_GATEWAY_HYPER_KEY)
const publishKey = trimEnv(process.env.SEED_PUBLISH_API_KEY)
if (!localUpstream && !key) {
  console.error(
    'Set SEED_GATEWAY_HYPER_KEY (operator z32) or SEED_GATEWAY_LOCAL_UPSTREAM before starting the proxy.',
  )
  process.exit(1)
}

const METER_ENV = ['UPLOAD_METER_URL', 'UPLOAD_METER_HOST', 'UPLOAD_METER_SECRET']
const unmetered = METER_ENV.filter((name) => !trimEnv(process.env[name]))
if (unmetered.length > 0 && process.env.NODE_ENV === 'production') {
  console.error(`Set ${unmetered.join(', ')} before starting the proxy: uploads must be charged.`)
  process.exit(1)
}
const meter =
  unmetered.length > 0
    ? undefined
    : createMeter({
        url: trimEnv(process.env.UPLOAD_METER_URL).replace(/\/$/, ''),
        host: trimEnv(process.env.UPLOAD_METER_HOST),
        secret: trimEnv(process.env.UPLOAD_METER_SECRET),
      })

const host = trimEnv(process.env.SEED_GATEWAY_PROXY_HOST) ?? '0.0.0.0'
const port = Number(trimEnv(process.env.SEED_GATEWAY_PROXY_PORT) || DEFAULT_PORT)
const internalPort = Number(trimEnv(process.env.SEED_GATEWAY_INTERNAL_PORT) || 0)
const storePath = trimEnv(process.env.SEED_GATEWAY_STORE_PATH)
const publicRawEnv = trimEnv(process.env.SEED_GATEWAY_PUBLIC_RAW_BASE)

const upstream = localUpstream
  ? createLocalUpstream(localUpstream)
  : createTunnel(() => createGatewayProxy({ key, mountPath: MOUNT_PATH, storePath, eager: true }))

const options = {
  upstream,
  corsOrigins: parseCorsOrigins(process.env.SEED_GATEWAY_CORS_ORIGINS),
  publishKey,
  readerSecret: trimEnv(process.env.READER_GATEWAY_SECRET),
  publicRawBase:
    publicRawEnv === 'off' ? undefined : (publicRawEnv ?? DEFAULT_PUBLIC_RAW_BASE).replace(/\/$/, ''),
}

async function listen(app, onPort) {
  app.on('error', (err) => {
    console.error('[seed-gateway-proxy] listen error:', err)
    process.exit(1)
  })
  app.keepAliveTimeout = KEEP_ALIVE_MS
  await new Promise((resolve) => {
    app.listen(onPort, host, resolve)
  })
  return app
}

const servers = []
if (internalPort) {
  servers.push(await listen(createApp(options), internalPort))
  console.log(`[seed-gateway-proxy] uncharged uploads for our own containers on :${internalPort}`)
}
servers.push(await listen(createApp({ ...options, meter }), port))
const mode = localUpstream ? `local-upstream → ${localUpstream}` : 'hyper-dht'
if (!publishKey) {
  console.warn(
    '[seed-gateway-proxy] SEED_PUBLISH_API_KEY is unset: uploads go without a publish key, and an operator with publish auth on answers 401.',
  )
}
if (!meter) {
  console.warn(`[seed-gateway-proxy] ${unmetered.join(', ')} unset: uploads are not charged.`)
}
console.log(`[seed-gateway-proxy] listening at http://${host}:${port}${MOUNT_PATH} (${mode})`)
console.log('[seed-gateway-proxy] leave this process running while the web app uses hybrid/hyper.')

const shutdown = async (signal) => {
  console.log(`[seed-gateway-proxy] ${signal}, closing…`)
  for (const server of servers) server.close()
  try {
    await upstream.close()
  } catch (err) {
    console.warn('[seed-gateway-proxy] error while closing tunnel:', err)
  }
  process.exit(0)
}

process.on('SIGINT', () => void shutdown('SIGINT'))
process.on('SIGTERM', () => void shutdown('SIGTERM'))
