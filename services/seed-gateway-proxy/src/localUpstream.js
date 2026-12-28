import { request } from 'node:http'
import { stripMountPath } from '@seedprotocol/gateway-hyper'
import { MOUNT_PATH } from './mount.js'

/** Forwards over HTTP to `SEED_GATEWAY_LOCAL_UPSTREAM` instead of the tunnel. */
export function createLocalUpstream(base) {
  // The upstream keeps its own path: `:1980` (the operator's tunnel entrypoint) has none;
  // the bridge `just up` runs on a Mac serves the same mount, `…:1986/api/seed-gateway`.
  const upstream = new URL(`${base}/`)
  const basePath = upstream.pathname.replace(/\/$/, '')

  function forward(req, answer) {
    const path = stripMountPath(req.url ?? '/', MOUNT_PATH)
    const target = new URL(`${basePath}${path.startsWith('/') ? '' : '/'}${path}`, upstream.origin)
    const headers = { ...req.headers, host: target.host }
    delete headers['content-length']

    const upstreamReq = request(target, { method: req.method, headers }, (upstreamRes) => {
      answer.writeHead(upstreamRes.statusCode ?? 502, upstreamRes.headers)
      upstreamRes.pipe(answer)
    })
    upstreamReq.on('error', (err) => {
      if (answer.destroyed) return // timed out, or the client left
      if (!answer.headersSent) {
        answer.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
      }
      answer.end(`Gateway local upstream error: ${err.message}`)
    })
    answer.once('close', () => {
      if (!answer.writableFinished) upstreamReq.destroy()
    })
    req.pipe(upstreamReq)
  }

  return { mode: 'local-upstream', forward, close: async () => {} }
}
