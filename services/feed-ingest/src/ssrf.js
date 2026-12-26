/**
 * Outbound fetch guard, as permapress_api/auto_publish/fetch_text.py does it in Django.
 *
 * URLs come from signed-in wallets and from feeds, and this sidecar sits on the Docker
 * network beside Postgres, Redis and the other sidecars, so every connection is checked
 * where it is made: the host is resolved, every address it resolves to must be public,
 * and the socket opens to the address that was checked. A redirect opens a new
 * connection through the same connector, and a DNS answer that changes between check
 * and connect has nothing to change.
 *
 * FEED_INGEST_ALLOW_HOSTS (comma-separated hostnames) skips the address check for
 * exactly those names. Both stacks set it for the feed fixture, which resolves to
 * Traefik's container address through a network alias.
 */

import dns from 'node:dns'
import net from 'node:net'
import { Agent, buildConnector, fetch as undiciFetch } from 'undici'

const BLOCKED_CODE = 'ERR_FEED_INGEST_HOST_NOT_ALLOWED'

// IPv4 ranges that are not globally routable (IANA special-purpose registry), plus
// multicast and the reserved 240/4.
const NON_PUBLIC_V4 = [
  ['0.0.0.0', 8],
  ['10.0.0.0', 8],
  ['100.64.0.0', 10],
  ['127.0.0.0', 8],
  ['169.254.0.0', 16],
  ['172.16.0.0', 12],
  ['192.0.0.0', 24],
  ['192.0.2.0', 24],
  ['192.88.99.0', 24],
  ['192.168.0.0', 16],
  ['198.18.0.0', 15],
  ['198.51.100.0', 24],
  ['203.0.113.0', 24],
  ['224.0.0.0', 4],
  ['240.0.0.0', 4],
]

// Only 2000::/3 is global unicast. Inside it: IETF protocol assignments (Teredo among
// them), documentation, and 6to4, which embeds an IPv4 address.
const NON_PUBLIC_V6 = [
  ['2001::', 23],
  ['2001:db8::', 32],
  ['2002::', 16],
]

const nonPublicV4 = new net.BlockList()
for (const [address, prefix] of NON_PUBLIC_V4) nonPublicV4.addSubnet(address, prefix, 'ipv4')
const globalV6 = new net.BlockList()
globalV6.addSubnet('2000::', 3, 'ipv6')
const nonPublicV6 = new net.BlockList()
for (const [address, prefix] of NON_PUBLIC_V6) nonPublicV6.addSubnet(address, prefix, 'ipv6')

/** The eight 16-bit groups of an IPv6 address, or null. */
function ipv6Groups(address) {
  let text = address
  const tail = []
  const lastColon = text.lastIndexOf(':')
  if (text.includes('.', lastColon)) {
    const v4 = text.slice(lastColon + 1)
    if (!net.isIPv4(v4)) return null
    const [a, b, c, d] = v4.split('.').map(Number)
    tail.push((a << 8) | b, (c << 8) | d)
    text = `${text.slice(0, lastColon + 1)}0:0`
  }
  const halves = text.split('::')
  if (halves.length > 2) return null
  const parse = (part) => (part ? part.split(':').map((g) => Number.parseInt(g, 16)) : [])
  const head = parse(halves[0])
  const rest = halves.length === 2 ? parse(halves[1]) : []
  let groups
  if (halves.length === 2) {
    groups = [...head, ...Array(8 - head.length - rest.length).fill(0), ...rest]
  } else {
    groups = head
  }
  if (tail.length) groups.splice(6, 2, ...tail)
  return groups.length === 8 ? groups : null
}

/**
 * True when `address` (an IP literal) is globally routable. An IPv4-mapped IPv6
 * address is judged as the IPv4 address it carries.
 */
export function isPublicAddress(address) {
  const ip = String(address ?? '').replace(/^\[|\]$/g, '').split('%', 1)[0]
  const family = net.isIP(ip)
  if (family === 4) return !nonPublicV4.check(ip, 'ipv4')
  if (family !== 6) return false
  const groups = ipv6Groups(ip)
  if (!groups) return false
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    const v4 = [groups[6] >> 8, groups[6] & 0xff, groups[7] >> 8, groups[7] & 0xff].join('.')
    return !nonPublicV4.check(v4, 'ipv4')
  }
  return globalV6.check(ip, 'ipv6') && !nonPublicV6.check(ip, 'ipv6')
}

function allowedHosts() {
  return new Set(
    String(process.env.FEED_INGEST_ALLOW_HOSTS ?? '')
      .split(',')
      .map((h) => h.trim().toLowerCase())
      .filter(Boolean),
  )
}

function blockedError() {
  const err = new Error('URL host is not allowed')
  err.code = BLOCKED_CODE
  err.statusCode = 400
  return err
}

/**
 * Hosts refused without resolving them: `localhost`, `.local` names and IP literals
 * that aren't public. A name that resolves to a private address is refused at connect.
 */
export function isBlockedHost(hostname) {
  const h = String(hostname ?? '').toLowerCase().replace(/^\[|\]$/g, '')
  if (allowedHosts().has(h)) return false
  if (h === 'localhost' || h.endsWith('.localhost') || h.endsWith('.local')) return true
  if (net.isIP(h)) return !isPublicAddress(h)
  return false
}

/**
 * Every address `hostname` resolves to, or a 400 error if any of them isn't public.
 * All of them, not the first: a name that answers with one public and one private
 * address would otherwise get through on a retry.
 *
 * @param {string} hostname
 * @returns {Promise<string[]>}
 */
export async function resolvePublic(hostname) {
  const h = String(hostname ?? '').toLowerCase().replace(/^\[|\]$/g, '')
  const allowed = allowedHosts().has(h)
  if (net.isIP(h)) {
    if (!allowed && !isPublicAddress(h)) throw blockedError()
    return [h]
  }
  if (!allowed && isBlockedHost(h)) throw blockedError()
  const answers = await dns.promises.lookup(h, { all: true, verbatim: true })
  const addresses = []
  for (const { address } of answers) {
    const ip = address.split('%', 1)[0]
    if (!allowed && !isPublicAddress(ip)) throw blockedError()
    if (!addresses.includes(ip)) addresses.push(ip)
  }
  if (!addresses.length) throw new Error(`Could not resolve ${h}`)
  return addresses
}

const baseConnect = buildConnector({})

function publicOnlyConnect(opts, callback) {
  resolvePublic(opts.hostname).then(
    (addresses) => {
      // TLS still sends SNI and verifies the certificate for the URL's host.
      const servername =
        opts.protocol === 'https:' && !net.isIP(opts.hostname)
          ? opts.servername || opts.hostname
          : opts.servername
      let i = 0
      const attempt = (lastErr) => {
        if (i >= addresses.length) {
          callback(lastErr ?? new Error(`Could not connect to ${opts.hostname}`), null)
          return
        }
        const hostname = addresses[i++]
        baseConnect({ ...opts, hostname, servername }, (err, socket) => {
          if (err) attempt(err)
          else callback(null, socket)
        })
      }
      attempt(null)
    },
    (err) => callback(err, null),
  )
}

const dispatcher = new Agent({ connect: publicOnlyConnect })

/**
 * Parse and scheme-check a URL, refusing hosts that are blocked without a lookup.
 *
 * @param {string} raw
 * @returns {URL}
 */
export function assertSafeHttpUrl(raw) {
  let targetUrl
  try {
    targetUrl = new URL(raw)
  } catch {
    const err = new Error('Invalid url')
    err.statusCode = 400
    throw err
  }
  if (targetUrl.protocol !== 'http:' && targetUrl.protocol !== 'https:') {
    const err = new Error('Only http(s) URLs are allowed')
    err.statusCode = 400
    throw err
  }
  if (isBlockedHost(targetUrl.hostname)) throw blockedError()
  return targetUrl
}

/**
 * `fetch` through the public-only connector. A refused address rejects with the
 * 400 error rather than undici's generic `fetch failed`.
 *
 * @param {string} url
 * @param {RequestInit} [init]
 */
export async function safeFetch(url, init = {}) {
  const target = assertSafeHttpUrl(url)
  try {
    return await undiciFetch(target.href, { ...init, dispatcher })
  } catch (err) {
    if (err?.cause?.code === BLOCKED_CODE) throw err.cause
    throw err
  }
}

/**
 * Read a response body, stopping as soon as it passes `maxBytes`. Counts decoded
 * bytes, so a compressed body counts at the size it inflates to.
 *
 * @param {Response} res
 * @param {number} maxBytes
 * @param {string} tooLargeMessage
 * @returns {Promise<Buffer>}
 */
export async function readBodyLimited(res, maxBytes, tooLargeMessage) {
  const { bytes } = await readBodyKeeping(res, { maxBytes, keepBytes: maxBytes }, tooLargeMessage)
  return bytes
}

/**
 * `readBodyLimited`, except that a body over `keepBytes` comes back as its size with `bytes`
 * null. A declared Content-Length answers without reading the body, unless it's compressed,
 * when the header counts the compressed bytes. Otherwise the rest is counted and dropped.
 *
 * @param {Response} res
 * @param {{ maxBytes: number, keepBytes: number }} limits
 * @param {string} tooLargeMessage
 * @returns {Promise<{ bytes: Buffer | null, byteLength: number }>}
 */
export async function readBodyKeeping(res, { maxBytes, keepBytes }, tooLargeMessage) {
  const tooLarge = () => {
    const err = new Error(tooLargeMessage)
    err.statusCode = 413
    return err
  }
  const declared = res.headers.get('content-length')
  const declaredBytes = declared && /^\d+$/.test(declared) ? Number(declared) : null
  if (declaredBytes !== null && declaredBytes > maxBytes) {
    await res.body?.cancel().catch(() => {})
    throw tooLarge()
  }
  if (declaredBytes !== null && declaredBytes > keepBytes && !res.headers.get('content-encoding')) {
    await res.body?.cancel().catch(() => {})
    return { bytes: null, byteLength: declaredBytes }
  }
  if (!res.body) return { bytes: Buffer.alloc(0), byteLength: 0 }
  let chunks = []
  let total = 0
  for await (const chunk of res.body) {
    total += chunk.byteLength
    // Leaving the loop cancels the stream, which closes the connection.
    if (total > maxBytes) throw tooLarge()
    if (total > keepBytes) chunks = null
    chunks?.push(chunk)
  }
  return { bytes: chunks && Buffer.concat(chunks, total), byteLength: total }
}

/** Discard a body without reading it. */
export async function discardBody(res) {
  try {
    await res.body?.cancel()
  } catch {
    // ignore
  }
}
