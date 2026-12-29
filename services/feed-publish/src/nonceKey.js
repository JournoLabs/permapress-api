/**
 * Seed 0.8.1's host nonce key: every try of one run publishes under the key Django names
 * (`run:<id>:<try>`), so of all those tries, from any process and with any seedLocalId, one
 * UserOp can land. Django keeps the key and the block read before its first try; these turn
 * what EntryPoint says landed under it into one outcome Django acts on.
 */
import { isNonceKeySpent } from './errors.js'

/**
 * What feed-publish publishes: a run's Post, or the Identity of a stand-in it mints first
 * (permapress 0251). One per publish; findPublishByNonceKey reads its uid on this model, so a
 * lookup must name the model the publish under that key had.
 */
export const PUBLISH_MODELS = ['Post', 'Identity']
export const DEFAULT_PUBLISH_MODEL = 'Post'

/** `modelName` from a request body (Post when absent), or `{ error }` for a 400. */
export function parseModelName(body) {
  const modelName = body?.modelName ?? DEFAULT_PUBLISH_MODEL
  if (!PUBLISH_MODELS.includes(modelName)) {
    return { error: `modelName must be ${PUBLISH_MODELS.join(' or ')}` }
  }
  return { modelName }
}

const NONCE_KEY_MAX_LEN = 256

/**
 * `nonceKey` and `fromBlock` from a request body, or `{ error }` for a 400. fromBlock is a
 * non-negative integer, as a number or a decimal string.
 */
export function parseNonceKeyRequest(body) {
  const nonceKey = body?.nonceKey
  if (typeof nonceKey !== 'string' || !nonceKey.trim() || nonceKey.length > NONCE_KEY_MAX_LEN) {
    return { error: 'Missing nonceKey' }
  }
  const raw = body?.fromBlock
  const text = typeof raw === 'number' && Number.isSafeInteger(raw) ? String(raw) : raw
  if (typeof text !== 'string' || !/^\d+$/.test(text)) {
    return { error: 'Missing fromBlock' }
  }
  return { nonceKey, fromBlock: BigInt(text) }
}

/**
 * One outcome from findPublishByNonceKey's answer. Seed 0.8.3 sends a publish too large for one
 * transaction as several parts (Seed ADR 0036), part k under its own key derived from the run's.
 * The Post is in the last part, so the last part that landed decides.
 *
 * - `none`: nothing landed under the key; a publish under it can still land.
 * - `sealed`: the last part landed and attested exactly one new Post, `seedUid`. `transactionHash`
 *   is that part's; `transactionHashes` holds every part's, part 1 first.
 * - `partial`: the parts that landed attested no Post, so the part holding it hasn't landed. Not
 *   sealed and not failed: a /publish under the same key continues it from the parts feed-publish's
 *   kept database recorded (Seed 0.8.4, src/resume.js). Without those rows (a lost database) Seed
 *   refuses it with NONCE_KEY_SPENT, and /publish answers `needs_check`.
 * - `reverted`: a publish of one part landed and reverted. It attested nothing but spent the key.
 * - `needs_check`: something landed that we can't settle alone: a part with several Posts, a Post
 *   in a part before the last, a later part that reverted after earlier ones attested, or a spent
 *   key whose UserOp isn't in the logs from fromBlock on. A person decides; feed-publish never
 *   picks a uid.
 *
 * "The Post" above is the seed of `modelName`: a stand-in's Identity goes by the same rules.
 *
 * With `kind: 'update'` (permapress 0269) the publish patches a Post already on chain, so no part
 * may attest a new one, and `patched` means every part that landed is an update's. Whether the last
 * holds the Post's own properties, or only files it refers to, takes a chain read: lookupNonceKey
 * turns `patched` into `sealed` or `partial`.
 */
export function landedOutcome(found, { kind = 'create', modelName = DEFAULT_PUBLISH_MODEL } = {}) {
  let parts = Array.isArray(found?.parts) ? found.parts : []
  if (parts.length === 0) {
    if (BigInt(found?.sequence ?? 0) === 0n) return { outcome: 'none' }
    // A spent key with no parts read: part 1 is all there is.
    parts = [{ part: 1, sequence: found.sequence, userOp: found.userOp }]
  }
  if (parts.some((p) => !p.userOp)) {
    return {
      outcome: 'needs_check',
      error:
        'A UserOp landed under this run’s nonce key, but not in the logs from the block saved with it.',
    }
  }
  const transactionHashes = parts.map((p) => p.userOp.transactionHash)
  const last = parts.at(-1).userOp
  const { transactionHash } = last
  if (!last.success) {
    if (parts.length === 1) return { outcome: 'reverted', transactionHash }
    return {
      outcome: 'needs_check',
      transactionHash,
      transactionHashes,
      error: `Part ${parts.length} of the publish under this run’s nonce key reverted after earlier parts landed.`,
    }
  }
  if (kind === 'update') {
    const created = parts.flatMap((p) => p.userOp.seedUids ?? [])
    if (created.length === 0) return { outcome: 'patched', transactionHash, transactionHashes }
    return {
      outcome: 'needs_check',
      seedUids: created,
      transactionHash,
      transactionHashes,
      error: 'A UserOp under this update’s nonce key attested a new Post.',
    }
  }
  const earlier = parts.slice(0, -1).flatMap((p) => p.userOp.seedUids ?? [])
  const seedUids = Array.isArray(last.seedUids) ? last.seedUids : []
  if (earlier.length > 0) {
    return {
      outcome: 'needs_check',
      seedUids: [...earlier, ...seedUids],
      transactionHash,
      transactionHashes,
      error: `The ${modelName} under this run’s nonce key landed in a part before the last.`,
    }
  }
  if (seedUids.length === 1) {
    return { outcome: 'sealed', seedUid: seedUids[0], transactionHash, transactionHashes }
  }
  if (seedUids.length === 0) {
    return {
      outcome: 'partial',
      partsLanded: parts.length,
      transactionHash,
      transactionHashes,
      error:
        parts.length === 1
          ? `Part 1 of the publish under this run’s nonce key landed, but not the part with the ${modelName}.`
          : `Parts 1 to ${parts.length} of the publish under this run’s nonce key landed, but not the part with the ${modelName}.`,
    }
  }
  return {
    outcome: 'needs_check',
    seedUids,
    transactionHash,
    transactionHashes,
    error: `The UserOp under this run’s nonce key attested ${seedUids.length} new ${modelName === 'Identity' ? 'Identities' : 'Posts'}.`,
  }
}

/**
 * The receipt of every transaction a `sealed` lookup found, part 1 first. Throws when the RPC has
 * none for one of them yet: Django asks again, where a receipt left out would be a wrong answer.
 */
export async function landedReceipts(landed, readReceipt) {
  const receipts = []
  for (const hash of landed.transactionHashes) {
    const receipt = await readReceipt(hash)
    if (!receipt) throw new Error(`No receipt yet for ${hash}`)
    receipts.push(receipt)
  }
  return receipts
}

/**
 * What landed under `nonceKey` from `sender`, read with `find` (findPublishByNonceKey).
 *
 * Seed 0.8.3 refuses a fromBlock more than 1,000,000 blocks behind the head (about 23 days on OP
 * Sepolia) with a RangeError rather than read that many logs. Then `find` runs again from the head
 * (`readHead`): each part's sequence is still read, but no logs, so nothing landed is still `none`
 * and anything that landed is `needs_check`.
 *
 * An update passes `kind: 'update'`, its Post's `seedUid` and `patchesPost(transactionHash)`, which
 * says whether that transaction attested a property of the Post (src/update.js).
 */
export async function lookupNonceKey({
  find,
  readHead,
  sender,
  nonceKey,
  fromBlock,
  kind,
  seedUid,
  patchesPost,
  modelName = DEFAULT_PUBLISH_MODEL,
}) {
  const params = { sender, nonceKey, fromBlock: BigInt(fromBlock), modelName }
  let found
  try {
    found = await find(params)
  } catch (err) {
    if (!(err instanceof RangeError) || !readHead) throw err
    found = await find({ ...params, fromBlock: BigInt(await readHead()) })
  }
  const landed = landedOutcome(found, { kind, modelName })
  if (landed.outcome !== 'patched') return landed
  // Seed sends the Post's own properties in the last part, after the files they refer to.
  const { transactionHash, transactionHashes } = landed
  if (await patchesPost(transactionHash)) {
    return { outcome: 'sealed', seedUid, transactionHash, transactionHashes }
  }
  return {
    outcome: 'partial',
    partsLanded: transactionHashes.length,
    transactionHash,
    transactionHashes,
    error: 'Part of the update under this nonce key landed, but not the part with the Post’s properties.',
  }
}

/**
 * Runs `publish()` and answers `/publish` or `/update`; a fresh seal carries `bytesSent` when given,
 * and the Post's `head` when `publish` read one.
 * A key that's already spent isn't a failure: Seed
 * refuses before uploading, and the answer is what landed under it, read with `find`. A sealed
 * key is a 200 like a fresh seal; a reverted or needs_check one is a 409 whose `outcome` says
 * which.
 *
 * Seed refuses a spent key only when this database has no rows for what landed under it, since
 * with them it goes on from the next part. Parts that landed without the Post are then `needs_check`:
 * only the database that recorded them could send the rest, and a new Post would be a second Seed.
 */
export async function publishUnderKey({
  publish,
  find,
  readHead,
  sender,
  nonceKey,
  fromBlock,
  bytesSent,
  kind,
  seedUid: updatedSeedUid,
  patchesPost,
  modelName,
}) {
  try {
    const { seedUid, head } = await publish()
    // What this publish uploaded; a spent key's answer sent nothing new, so it has none.
    const sent = Number.isInteger(bytesSent) ? { bytesSent } : {}
    return { status: 200, body: { outcome: 'sealed', seedUid, ...sent, ...(head ? { head } : {}) } }
  } catch (err) {
    if (!isNonceKeySpent(err)) throw err
    let landed = await lookupNonceKey({
      find,
      readHead,
      sender,
      nonceKey,
      fromBlock,
      kind,
      seedUid: updatedSeedUid,
      patchesPost,
      modelName,
    })
    if (landed.outcome === 'partial') {
      const { partsLanded: _parts, ...rest } = landed
      landed = {
        ...rest,
        outcome: 'needs_check',
        error: `${landed.error} feed-publish has no record of sending them, so it can’t send the rest.`,
      }
    }
    return {
      status: landed.outcome === 'sealed' ? 200 : 409,
      body: { ...landed, code: 'NONCE_KEY_SPENT', alreadyLanded: true },
    }
  }
}
