/**
 * Session keys held by the key signer (services/key-signer) rather than sent to us.
 *
 * Django sends either `sessionKeyPrivateKey` (a grant made before the signer, or no
 * KEY_SIGNER_URL) or `sessionKey: { keyId, address }` (a key in KMS), never both. For the second,
 * thirdweb's smart wallet gets a `personalAccount` and Seed a `SeedSigner` that both forward to
 * the signer. A UserOp goes as the UserOp itself (permapress 0319): thirdweb passes it as
 * `originalMessage` beside its hash, and it is sent only when it hashes to that message, so the
 * signer can check it against its policy. Each data item's deep hash (48 bytes) and Seed's
 * recovery message go as raw bytes. Nothing else is signed with a session key, so anything else,
 * a 32-byte message without its UserOp included, is refused here.
 *
 * Env: KEY_SIGNER_URL, KEY_SIGNER_REGION, KEY_SIGNER_SIGN_ACCESS_KEY_ID, KEY_SIGNER_SIGN_SECRET_ACCESS_KEY
 * (the signer stack's sign user). Requests are SigV4-signed for the function URL (service lambda).
 */
import { Sha256 } from '@aws-crypto/sha256-js'
import { SignatureV4 } from '@smithy/signature-v4'
import { ethers } from 'ethers'
import { fromEthersWallet } from '@seedprotocol/publish'
import { userOpFromOriginalMessage, userOpHashV06 } from './userOpHash.js'

const RAW_ONLY = 'remote session keys sign raw messages only'
const SIGN_TIMEOUT_MS = 10_000
// Seed personal_signs this before each data item to recover the signer's public key
// (createSignedDataItemWithAccount). Any valid signature recovers the same key, so one per key
// serves every data item and costs the signer one call instead of one per item.
const SEED_RECOVERY = ethers.hexlify(new TextEncoder().encode('seed-recovery'))
const recoverySignatures = new Map()

// Seed's attemptStatusAfterFailedSend reads each error's `message details code` and calls a send
// that failed with "ACTION_REJECTED" not sent: the attempt closes and Try again sends under the
// same nonce key. Every signer error means nothing was signed, so nothing was sent.
const NOT_SENT = 'ACTION_REJECTED: the key signer signed nothing'

/** The signer didn't answer, answered 5xx, or refused our credentials: nothing was signed. */
export class SignerUnavailable extends Error {
  constructor(message) {
    super(`The key signer is unavailable: ${message}`)
    this.name = 'SignerUnavailable'
    this.code = 'KEY_SIGNER_UNAVAILABLE'
    this.details = NOT_SENT
  }
}

/** The key reached its hourly limit: nothing was signed. */
export class SignerRateLimited extends Error {
  constructor() {
    super('The key signer’s hourly limit for this key is reached')
    this.name = 'SignerRateLimited'
    this.code = 'KEY_SIGNER_RATE_LIMITED'
    this.details = NOT_SENT
  }
}

/** The signer has no usable key by that id: disabled when the grant was renewed or revoked. */
export class SignerKeyGone extends Error {
  constructor() {
    super('The key signer has no usable key for this grant')
    this.name = 'SignerKeyGone'
    this.code = 'KEY_SIGNER_KEY_GONE'
    this.details = NOT_SENT
  }
}

/**
 * The signer's policy refused the UserOp (422 policy_<rule>): nothing was signed. `rule` is
 * `policy_budget` when the key's or the environment's hourly spending budget is spent, which a
 * later hour clears; any other rule refuses the same UserOp again.
 */
export class SignerRefused extends Error {
  constructor(rule) {
    super(`The key signer refused this UserOp: ${rule}`)
    this.name = 'SignerRefused'
    this.code = 'KEY_SIGNER_REFUSED'
    this.rule = rule
    this.details = NOT_SENT
  }
}

function refuse() {
  return Promise.reject(new Error(RAW_ONLY))
}

function rawBytes(message) {
  const raw = message && typeof message === 'object' ? message.raw : undefined
  if (raw === undefined) throw new Error(RAW_ONLY)
  return typeof raw === 'string' ? ethers.getBytes(raw) : new Uint8Array(raw)
}

/**
 * What a 32-byte UserOp hash is sent as: `{ userOp }` when thirdweb's `originalMessage` hashes to
 * it on `entryPoint` and `chainId`. A mismatch means thirdweb changed what it passes, so nothing
 * is sent and the run fails as if the signer were unavailable.
 */
export function userOpPayload(raw, originalMessage, { entryPoint, chainId }) {
  if (originalMessage === undefined) {
    throw new SignerUnavailable('a 32-byte message came without its UserOp, and the signer signs UserOps')
  }
  let userOp
  try {
    userOp = userOpFromOriginalMessage(originalMessage)
  } catch (err) {
    throw new SignerUnavailable(`the UserOp beside the message didn’t parse (${err.message})`)
  }
  if (userOpHashV06(userOp, entryPoint, chainId) !== ethers.hexlify(raw).toLowerCase()) {
    throw new SignerUnavailable('the UserOp beside the message doesn’t hash to it, so nothing was sent')
  }
  return { userOp }
}

/**
 * thirdweb's personalAccount and Seed's SeedSigner for a key the signer holds.
 * `sign({ message: Uint8Array } | { userOp }, runRef)` returns the 65-byte signature hex.
 * `entryPoint` and `chainId` are what a UserOp's hash is checked against.
 */
export function remoteSessionKey({ address, sign, runRef, entryPoint, chainId }) {
  const signMessage = async ({ message, originalMessage }) => {
    const raw = rawBytes(message)
    if (raw.length !== 32) return sign({ message: raw }, runRef)
    return sign(userOpPayload(raw, originalMessage, { entryPoint, chainId }), runRef)
  }
  const personalAccount = {
    address,
    signMessage,
    signTypedData: refuse,
    sendTransaction: refuse,
  }
  // fromEthersWallet brands the signer Seed checks for (brandSigner itself isn't on the package's
  // entry point). It calls signMessage with bytes for a raw message and a string otherwise.
  // Seed signs data items (48 bytes) and its recovery message with it, never a UserOp.
  const signBytes = async (bytes) => {
    const key = address.toLowerCase()
    if (ethers.hexlify(bytes) !== SEED_RECOVERY) return sign({ message: bytes }, runRef)
    if (!recoverySignatures.has(key)) recoverySignatures.set(key, await sign({ message: bytes }, runRef))
    return recoverySignatures.get(key)
  }
  const { signer: seedSigner } = fromEthersWallet({
    address,
    signMessage: async (message) =>
      typeof message === 'string' ? refuse() : signBytes(new Uint8Array(message)),
    signTypedData: refuse,
  })
  return { personalAccount, seedSigner }
}

/** A client for the signer's /sign. `fetch` is injectable for tests. */
export function signerClient({ url, region, credentials, fetch = globalThis.fetch }) {
  const endpoint = new URL('sign', url.endsWith('/') ? url : `${url}/`)
  const sigv4 = new SignatureV4({ service: 'lambda', region, credentials, sha256: Sha256 })

  return {
    /** Signs `{ message: Uint8Array }` (raw bytes) or `{ userOp }` (checked by the signer's policy). */
    async sign(keyId, payload, runRef) {
      const form = payload.userOp ? { userOp: payload.userOp } : { message: ethers.hexlify(payload.message) }
      const body = JSON.stringify({ keyId, ...form, runRef })
      const signed = await sigv4.sign({
        method: 'POST',
        protocol: endpoint.protocol,
        hostname: endpoint.hostname,
        port: endpoint.port ? Number(endpoint.port) : undefined,
        path: endpoint.pathname,
        headers: { host: endpoint.host, 'content-type': 'application/json' },
        body,
      })
      let res
      try {
        res = await fetch(endpoint.href, {
          method: 'POST',
          headers: signed.headers,
          body,
          signal: AbortSignal.timeout(SIGN_TIMEOUT_MS),
        })
      } catch (err) {
        throw new SignerUnavailable(err instanceof Error ? err.message : String(err))
      }
      if (res.status === 429) throw new SignerRateLimited()
      if (res.status === 404) throw new SignerKeyGone()
      if (res.status === 422) {
        const answer = await res.json().catch(() => ({}))
        if (typeof answer.error === 'string' && answer.error.startsWith('policy_')) {
          throw new SignerRefused(answer.error)
        }
        throw new SignerUnavailable(`HTTP 422 ${answer.error ?? ''}`.trim())
      }
      if (res.status !== 200) throw new SignerUnavailable(`HTTP ${res.status}`)
      const answer = await res.json().catch(() => ({}))
      if (typeof answer.signature !== 'string') throw new SignerUnavailable('no signature in its answer')
      return answer.signature
    },
  }
}

/**
 * The signer client from KEY_SIGNER_* env, or null when KEY_SIGNER_URL is unset. With the URL set,
 * throws naming any other variable that is missing: a signature made without one can only be
 * refused, which would read as an outage and tell the owner to try again.
 */
export function signerClientFromEnv(env = process.env) {
  const url = env.KEY_SIGNER_URL?.trim()
  if (!url) return null
  const names = ['KEY_SIGNER_REGION', 'KEY_SIGNER_SIGN_ACCESS_KEY_ID', 'KEY_SIGNER_SIGN_SECRET_ACCESS_KEY']
  const [region, accessKeyId, secretAccessKey] = names.map((name) => env[name]?.trim())
  const missing = names.filter((name) => !env[name]?.trim())
  if (missing.length) throw new Error(`KEY_SIGNER_URL is set but ${missing.join(', ')} is unset`)
  return signerClient({ url, region, credentials: { accessKeyId, secretAccessKey } })
}

/**
 * The session key a /publish or /anchor body names: { sessionKey: { privateKey } } or
 * { sessionKey: { keyId, address } }, or { status: 400, error } for neither or both.
 */
export function sessionKeyFromBody(body) {
  const hasLocal = body.sessionKeyPrivateKey !== undefined
  const hasRemote = body.sessionKey !== undefined
  if (hasLocal && hasRemote) {
    return { status: 400, error: 'Send sessionKeyPrivateKey or sessionKey, not both' }
  }
  if (hasRemote) {
    const { keyId, address } = body.sessionKey ?? {}
    if (typeof keyId !== 'string' || !keyId || typeof address !== 'string' || !ethers.isAddress(address)) {
      return { status: 400, error: 'sessionKey needs keyId and address' }
    }
    return { sessionKey: { keyId, address } }
  }
  if (typeof body.sessionKeyPrivateKey !== 'string' || body.sessionKeyPrivateKey.length < 10) {
    return { status: 400, error: 'Missing sessionKeyPrivateKey' }
  }
  return { sessionKey: { privateKey: body.sessionKeyPrivateKey } }
}
