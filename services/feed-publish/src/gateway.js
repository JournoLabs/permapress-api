/**
 * Seed's gateway config: the same gateway as the app (Path B), so Seed takes its upload, read and
 * GraphQL URLs from our seed-gateway-proxy. Without it Seed falls back to app.seedprotocol.io /
 * ar.seedprotocol.io.
 *
 * `probeProxy: false` because the address is fixed. Seed otherwise reads the proxy's `/info` first
 * and throws when that fails, which stopped requests that only read the chain (`/lookup`) on a
 * moment's gateway trouble, and every request for 60 s after it. With the gateway down, a publish
 * fails at its upload.
 */
export function seedGatewayConfig(proxyBaseUrl) {
  return { transport: 'http-gateway', proxyBaseUrl, hyper: { probeProxy: false } }
}
