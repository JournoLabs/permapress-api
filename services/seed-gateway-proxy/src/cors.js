const METHODS = 'GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS'
const HEADERS = 'Content-Type, Accept, Authorization, X-Requested-With, X-Seed-Publish-Authorization'

/** `SEED_GATEWAY_CORS_ORIGINS`: origins between commas, or `*`. */
export function parseCorsOrigins(raw) {
  return (raw ?? '')
    .split(',')
    .map((origin) => origin.trim())
    .filter(Boolean)
}

/** Sets the CORS headers when the request's origin is one of `origins`; false when it isn't. */
export function applyCors(origins, req, res) {
  const { origin } = req.headers
  const allowAll = origins.includes('*')
  // Also without an Origin: a cache must not give that answer to a request that has one.
  if (!allowAll) res.setHeader('Vary', 'Origin')
  if (!origin || !(allowAll || origins.includes(origin))) return false

  res.setHeader('Access-Control-Allow-Origin', allowAll ? '*' : origin)
  res.setHeader('Access-Control-Allow-Methods', METHODS)
  res.setHeader('Access-Control-Allow-Headers', HEADERS)
  res.setHeader('Access-Control-Max-Age', '86400')
  return true
}
