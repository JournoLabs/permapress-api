// The key signer: one Lambda behind a function URL with IAM auth.
//
//   POST /keys          { grantRef, managedAddress } → 201 { keyId, address }
//   POST /keys/tag      { keyId, managedAddress }    → 204
//   POST /sign          { keyId, message, runRef }   → 200 { signature }
//   POST /sign          { keyId, userOp, runRef }    → 200 { signature } | 422 { error: policy_<rule> }
//   POST /keys/disable  { keyId }                    → 204
//
// Callers sign their requests with SigV4; the function URL checks the signature, and this handler
// checks the caller's ARN against CREATE_CALLER_ARNS (/keys, /keys/tag, /keys/disable) or
// SIGN_CALLER_ARNS (/sign), comma-separated. Anyone else gets 403.
//
// Every key is tagged managedAddress: the managed account (lowercased) whose session key it is,
// which the policy check of permapress 0319 holds a UserOp's sender to. /keys tags it at creation.
// /keys/tag tags a key made before that, once: the same value again answers 204, another 409
// { error: "already_tagged" }, and a key that isn't this environment's signer key 404. The role
// can't change a managedAddress tag once set (template.yaml). /keys/tag goes once every key made
// before it is tagged.
//
// /sign personal_signs a raw message of 32 bytes (a UserOp hash), 48 bytes (an ANS-104 deep hash)
// or the 13 bytes "seed-recovery" exactly (Seed signs that before each data item to recover the
// signer's public key; a signature over a fixed string can't stand for a UserOp or a data item),
// and nothing else: 400 for any other message. Each key may sign SIGN_LIMIT_PER_HOUR times
// (default 600) per clock hour; past that it answers 429 { error: "rate_limited" } and signs
// nothing. Every signature is logged before it is returned; if the log can't be written the
// signature is withheld (500). A disabled, deleted or unknown key answers 404.
//
// /sign with `userOp` (permapress 0319) takes an EntryPoint v0.6 UserOp, computes its hash for the
// stack's EntryPoint and chain id, and checks it against the policy (src/policy.js) and the
// spending budgets before it personal_signs the hash. In POLICY_MODE=report it signs whatever the
// result and logs the first rule it would refuse as `wouldRefuse`; in enforce it answers 422
// { error: "policy_<rule>" }, signs nothing, and logs the refusal. Either way the hourly count
// goes up, and each would-be or actual refusal writes a log line starting POLICY_REFUSAL_MARKER,
// which the stack's metric filter counts and alarms on. A 32-byte `message` still signs blind.
//
// /keys/disable disables the key and schedules its deletion in 30 days. Repeating it answers 204.
import { derToEthSignature, personalDigest, spkiToAddress } from './ethSignature.js'
import { KEY_APP_TAG, MANAGED_ADDRESS_TAG } from './kms.js'
import { checkUserOp, policyConfig } from './policy.js'
import { parseUserOp, userOpHash, UserOpInvalid } from './userOp.js'

export const POLICY_REFUSAL_MARKER = 'KEY_SIGNER_POLICY_REFUSAL'

const DEFAULT_LIMIT_PER_HOUR = 600
const GONE = new Set(['NotFoundException', 'DisabledException', 'KMSInvalidStateException'])
const RUN_REF_MAX = 200
const SEED_RECOVERY_HEX = Buffer.from('seed-recovery').toString('hex')

class HttpError extends Error {
  constructor(status, error) {
    super(error)
    this.status = status
  }
}

function respond(status, body) {
  return {
    statusCode: status,
    headers: body === undefined ? {} : { 'content-type': 'application/json' },
    body: body === undefined ? '' : JSON.stringify(body),
  }
}

function arnList(value) {
  return new Set(
    (value ?? '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
  )
}

function parseBody(event) {
  const raw = event.isBase64Encoded
    ? Buffer.from(event.body ?? '', 'base64').toString('utf8')
    : (event.body ?? '')
  try {
    const body = raw ? JSON.parse(raw) : {}
    if (!body || typeof body !== 'object' || Array.isArray(body)) throw new Error()
    return body
  } catch {
    throw new HttpError(400, 'invalid_json')
  }
}

function requireString(body, name, max = 256) {
  const v = body[name]
  if (typeof v !== 'string' || !v || v.length > max) throw new HttpError(400, `missing_${name}`)
  return v
}

function parseAddress(body, name) {
  const v = body[name]
  if (typeof v !== 'string' || !v) throw new HttpError(400, `missing_${name}`)
  if (!/^0x[0-9a-fA-F]{40}$/.test(v)) throw new HttpError(400, `invalid_${name}`)
  return v.toLowerCase()
}

function parseMessage(value) {
  if (typeof value !== 'string' || !/^0x([0-9a-fA-F]{2})*$/.test(value)) {
    throw new HttpError(400, 'message_not_hex')
  }
  const length = (value.length - 2) / 2
  const recovery = value.slice(2).toLowerCase() === SEED_RECOVERY_HEX
  if (length !== 32 && length !== 48 && !recovery) throw new HttpError(400, 'message_length')
  return { bytes: Uint8Array.from(Buffer.from(value.slice(2), 'hex')), length }
}

export function makeHandler({ kms, store, env = process.env, now = () => new Date() }) {
  const createCallers = arnList(env.CREATE_CALLER_ARNS)
  const signCallers = arnList(env.SIGN_CALLER_ARNS)
  const limit = Number(env.SIGN_LIMIT_PER_HOUR) || DEFAULT_LIMIT_PER_HOUR
  const environment = env.ENVIRONMENT ?? ''
  // A bad policy parameter fails every UserOp (500) rather than the container, so bare-hash
  // signing goes on and the error is in the log.
  let policy = null
  let policyError = null
  try {
    policy = policyConfig(env)
  } catch (err) {
    policyError = err.message
  }
  // A key's public key never changes, nor does its managedAddress tag once set: one
  // GetPublicKey and one ListResourceTags per key per container. A key not tagged yet is
  // read again each time, so it is seen once /keys/tag tags it.
  const keys = new Map()

  async function keyOf(keyId) {
    const cached = keys.get(keyId)
    if (cached?.managedAddress) return cached
    const address = cached?.address ?? spkiToAddress(await kms.getPublicKey(keyId))
    const tags = await kms.getTags(keyId)
    const key = { address, managedAddress: tags[MANAGED_ADDRESS_TAG]?.toLowerCase() ?? null }
    keys.set(keyId, key)
    return key
  }

  async function createKey(body) {
    const grantRef = requireString(body, 'grantRef')
    const managedAddress = parseAddress(body, 'managedAddress')
    const { keyId } = await kms.createKey({ grantRef, managedAddress })
    const address = spkiToAddress(await kms.getPublicKey(keyId))
    keys.set(keyId, { address, managedAddress })
    return respond(201, { keyId, address })
  }

  async function tagKey(body) {
    const keyId = requireString(body, 'keyId')
    const managedAddress = parseAddress(body, 'managedAddress')
    const tags = await kms.getTags(keyId)
    if (tags.app !== KEY_APP_TAG || (environment && tags.environment !== environment)) {
      throw new HttpError(404, 'key_unavailable')
    }
    const current = tags[MANAGED_ADDRESS_TAG]?.toLowerCase()
    if (current === managedAddress) return respond(204)
    if (current) throw new HttpError(409, 'already_tagged')
    // A cached entry without a managedAddress is read again on its next use.
    await kms.tagManagedAddress(keyId, managedAddress)
    return respond(204)
  }

  function parseUserOpBody(value) {
    if (policyError) {
      console.error('key-signer policy configuration:', policyError)
      throw new HttpError(500, 'policy_config')
    }
    if (!policy) throw new HttpError(400, 'user_op_unsupported')
    try {
      return parseUserOp(value)
    } catch (err) {
      if (err instanceof UserOpInvalid) throw new HttpError(400, err.message)
      throw err
    }
  }

  async function signAndLog({ keyId, key, bytes, hex, length, entry }) {
    const digest = personalDigest(bytes)
    const der = await kms.sign(keyId, digest)
    const signature = await derToEthSignature(der, digest, key.address)
    await store.logSignature({ ...entry, keyId, managedAddress: key.managedAddress, message: hex, length, signature })
    return respond(200, { signature })
  }

  async function sign(body, callerArn) {
    const keyId = requireString(body, 'keyId')
    const runRef = requireString(body, 'runRef', RUN_REF_MAX)
    if (body.userOp !== undefined && body.message !== undefined) {
      throw new HttpError(400, 'message_or_user_op')
    }
    const op = body.userOp !== undefined ? parseUserOpBody(body.userOp) : null
    const message = op ? null : parseMessage(body.message)
    const at = now()
    const hour = at.toISOString().slice(0, 13)
    const count = await store.countAndIncrement(keyId, hour)
    if (count > limit) return respond(429, { error: 'rate_limited' })
    const key = await keyOf(keyId)
    const entry = { runRef, callerArn, at: at.toISOString() }
    if (!op) {
      return signAndLog({ keyId, key, bytes: message.bytes, hex: body.message.toLowerCase(), length: message.length, entry })
    }

    const hash = userOpHash(op, policy)
    const { failed, fields, cost } = checkUserOp(op, { managedAddress: key.managedAddress, runRef, config: policy })
    const enforce = policy.mode === 'enforce'
    // A UserOp refused for another rule is charged nothing.
    if (!enforce || failed.length === 0) {
      const charged = await store.chargeBudgets(keyId, hour, cost, policy.keySpendPerHour, policy.envSpendPerHour)
      if (!charged.ok) {
        failed.push('policy_budget')
        fields.overBudget = charged.over
      }
    }
    const rule = failed[0] ?? null
    if (rule) {
      console.log(
        `${POLICY_REFUSAL_MARKER} ${JSON.stringify({ mode: policy.mode, rule, failed, keyId, runRef, managedAddress: key.managedAddress, userOpHash: hash, ...fields })}`,
      )
    }
    if (rule && enforce) {
      await store.logSignature({
        ...entry,
        keyId,
        managedAddress: key.managedAddress,
        message: hash,
        length: 32,
        userOp: fields,
        refused: rule,
      })
      return respond(422, { error: rule })
    }
    return signAndLog({
      keyId,
      key,
      bytes: Uint8Array.from(Buffer.from(hash.slice(2), 'hex')),
      hex: hash,
      length: 32,
      entry: { ...entry, userOp: fields, ...(rule ? { wouldRefuse: rule } : {}) },
    })
  }

  async function disableKey(body) {
    const keyId = requireString(body, 'keyId')
    for (const step of [kms.disableKey, kms.scheduleKeyDeletion]) {
      try {
        await step.call(kms, keyId)
      } catch (err) {
        // Already pending deletion: a repeat, which is done.
        if (err?.name === 'KMSInvalidStateException') break
        throw err
      }
    }
    keys.delete(keyId)
    return respond(204)
  }

  const routes = {
    '/keys': { callers: createCallers, run: createKey },
    '/keys/tag': { callers: createCallers, run: tagKey },
    '/keys/disable': { callers: createCallers, run: disableKey },
    '/sign': { callers: signCallers, run: sign },
  }

  return async function handler(event) {
    const method = event.requestContext?.http?.method
    const route = routes[event.rawPath]
    if (!route) return respond(404, { error: 'not_found' })
    if (method !== 'POST') return respond(405, { error: 'method_not_allowed' })
    const callerArn = event.requestContext?.authorizer?.iam?.userArn
    if (!callerArn || !route.callers.has(callerArn)) return respond(403, { error: 'forbidden' })
    try {
      return await route.run(parseBody(event), callerArn)
    } catch (err) {
      if (err instanceof HttpError) return respond(err.status, { error: err.message })
      if (GONE.has(err?.name)) return respond(404, { error: 'key_unavailable' })
      console.error('key-signer error:', err?.name, err?.message)
      return respond(500, { error: 'internal' })
    }
  }
}
