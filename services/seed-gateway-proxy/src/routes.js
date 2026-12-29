/**
 * What the public port forwards. Our publish key goes on every upload the operator gets from us, so
 * a path that isn't listed here is a 404 rather than something the operator decides.
 *
 * The paths are the ones Seed's packages build from a gateway's base URL, and `/price`, which the
 * app reads for its cost estimate.
 */
const UPLOAD_PATH = '/api/upload/arweave/batch'
// An Arweave id is 43 base64url characters.
const ID = '[A-Za-z0-9_-]{43}'
const READS = [
  new RegExp(`^/api/upload/arweave/(data|status)/${ID}$`),
  // An item, or a file under a manifest: links to either are tried on every gateway we read from.
  new RegExp(`^(/raw)?/${ID}(/[\\w.~!$&'()*+,;=:@%/-]*)?$`),
  /^\/info$/,
  /^\/price\/\d+$/,
]
// `..`, or a separator or dot written so that only a later server sees it.
const TRAVERSAL = /(^|\/)\.{1,2}(\/|$)|%(2e|2f|5c)/i

/** `'upload'`, `'read'`, or null for a path we don't forward. `pathname` is without the mount. */
export function publicRoute(method, pathname) {
  if (method === 'POST') {
    if (pathname === UPLOAD_PATH) return 'upload'
    return pathname === '/graphql' ? 'read' : null
  }
  if (method !== 'GET' && method !== 'HEAD') return null
  if (TRAVERSAL.test(pathname)) return null
  return READS.some((read) => read.test(pathname)) ? 'read' : null
}
