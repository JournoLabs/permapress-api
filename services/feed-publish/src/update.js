/**
 * Updates to a Post Auto-publish already published (permapress 0269). Django sends the changed
 * properties, the post's seed uid and the head it expects; this loads the post from EAS, refuses
 * when it was unpublished or its head moved, sets the values and publishes a `patch`. Kept out of
 * index.js, which starts the server on import, so tests can drive it with fakes.
 */

import { and, eq, isNull, or } from 'drizzle-orm'
import { attestedFromReceipt } from './anchor.js'
import { outcomeUnknown } from './resume.js'

const UID_RE = /^0x[0-9a-fA-F]{64}$/
const ZERO_UID = `0x${'0'.repeat(64)}`

export const isUid = (value) => typeof value === 'string' && UID_RE.test(value)

/**
 * `{ propertyName: attestationUid }` for every property the post has an attestation for. Two
 * heads differ exactly when some property was attested again, by anyone, in between.
 */
export function readHead(item) {
  const head = {}
  for (const property of item?.properties ?? []) {
    const name = property?.propertyName
    const uid = property?.uid
    if (typeof name !== 'string' || typeof uid !== 'string') continue
    if (!UID_RE.test(uid) || uid.toLowerCase() === ZERO_UID) continue
    head[name] = uid.toLowerCase()
  }
  return head
}

/** Property names whose attestation differs between two heads, sorted. */
export function headDifference(expected, current) {
  const names = new Set([...Object.keys(expected ?? {}), ...Object.keys(current ?? {})])
  return [...names]
    .filter((name) => (expected?.[name] ?? '').toLowerCase() !== (current?.[name] ?? '').toLowerCase())
    .sort()
}

/** `{ seedUid, propertyBag, expectHead | overrideHead }` from a request body, or `{ error }`. */
export function parseUpdateRequest(body) {
  const seedUid = body?.seedUid
  if (!isUid(seedUid)) return { error: 'Missing seedUid' }
  const propertyBag = body?.propertyBag
  if (!propertyBag || typeof propertyBag !== 'object' || Array.isArray(propertyBag)) {
    return { error: 'Missing propertyBag' }
  }
  if (Object.keys(propertyBag).length === 0) return { error: 'Nothing to update' }
  const overrideHead = body?.overrideHead === true
  const expectHead = body?.expectHead
  if (!overrideHead && (!expectHead || typeof expectHead !== 'object')) {
    return { error: 'Missing expectHead' }
  }
  return { seedUid, propertyBag, expectHead: overrideHead ? null : expectHead, overrideHead }
}

export class UpdateRefused extends Error {
  constructor(code, message, extra = {}) {
    super(message)
    this.name = 'UpdateRefused'
    this.code = code
    this.extra = extra
  }
}

/**
 * Deletes the post's local values no publish has attested. The Seed database is kept between
 * tries, so a try that failed before sending leaves its values there, and a patch sends every
 * unattested value: a later update would publish text the feed has since dropped. Seed 0.8.5 has no
 * call for this. "Unattested" is Seed's isPublishedMetadataRow: no uid, and not derived from one.
 * Returns how many rows went.
 */
export async function clearUnsentEdits(db, metadata, seedLocalId) {
  const gone = await db
    .delete(metadata)
    .where(
      and(
        eq(metadata.seedLocalId, seedLocalId),
        or(isNull(metadata.uid), eq(metadata.uid, ''), eq(metadata.uid, ZERO_UID)),
        isNull(metadata.derivedFromUid),
      ),
    )
    .returning({ localId: metadata.localId })
  return gone.length
}

/**
 * Whether `transactionHash` attested a property of the Post: an attestation by `attester` that
 * refers to a Version of `seedUid`. A large update goes out in parts and only the last holds the
 * Post's own properties. Throws when the chain can't answer yet, so a gap never reads as a no.
 */
export async function patchesPost({
  transactionHash,
  seedUid,
  attester,
  easAddress,
  readReceipt,
  readAttestation,
}) {
  const receipt = await readReceipt(transactionHash)
  if (!receipt) throw new Error(`No receipt yet for ${transactionHash}`)
  const refOf = async (uid) => {
    const attestation = await readAttestation(uid)
    if (!attestation || attestation.uid === ZERO_UID) throw new Error(`No attestation yet for ${uid}`)
    return attestation.refUID.toLowerCase()
  }
  const checked = new Set()
  for (const { uid } of attestedFromReceipt(receipt, { easAddress, attester })) {
    const versionUid = await refOf(uid)
    if (versionUid === ZERO_UID || checked.has(versionUid)) continue
    checked.add(versionUid)
    if ((await refOf(versionUid)) === seedUid.toLowerCase()) return true
  }
  return false
}

/** The publish actor for an update, once an earlier send of it is settled. */
export async function startUpdate({ manager, item, managedAddress, wallet, options }) {
  const { seedLocalId } = item
  // As startPublish (resume.js): createPublish resolves undefined while a send is open.
  if ((await manager.publishBlocker(seedLocalId)) === 'attempt_open') {
    const settled = await manager.settleAttestationAttempt(seedLocalId, managedAddress)
    if (settled.status === 'unknown') throw outcomeUnknown(seedLocalId, settled.reason)
  }
  const proc = await manager.createPublish(item, managedAddress, wallet, options)
  if (!proc) {
    const blocker = await manager.publishBlocker(seedLocalId).catch(() => 'unknown')
    throw new Error(`Update did not start (publish blocker: ${blocker})`)
  }
  return proc
}

/**
 * Loads the post, checks it, sets the changed values and publishes the patch. Throws
 * UpdateRefused (sent nothing) for a post that isn't there, was unpublished, or changed since
 * `expectHead`. Returns `{ seedUid, head }`, the head read after the patch.
 *
 * When a part of this update has landed (`hasRecordedPart`), its values are still in the database
 * and Seed sends what is left: setting them again would upload and attest the files twice. The
 * properties waiting to go out have no uid then, so the head check leaves those out.
 *
 * deps: loadPost(seedUid) → item | undefined; hasRecordedPart(); clearUnsent(item) → the item,
 * loaded again when something was dropped; setValues(item, bag); publishPatch(item).
 */
export async function updatePost(
  { loadPost, hasRecordedPart, clearUnsent, setValues, publishPatch },
  request,
) {
  const { seedUid, propertyBag, expectHead } = request
  const resuming = await hasRecordedPart()
  let item = await loadPost(seedUid)
  if (item && !resuming) item = await clearUnsent(item)
  if (!item) {
    throw new UpdateRefused('SEED_NOT_FOUND', `No Post ${seedUid} from this account on EAS.`)
  }
  if (item.isRevoked) {
    // Never republish what the owner unpublished (permapress 0085); the session key can't
    // revoke, and an update would attest onto a revoked seed.
    throw new UpdateRefused('UNPUBLISHED', 'This post was unpublished.')
  }
  const before = readHead(item)
  if (expectHead) {
    const changed = headDifference(expectHead, before).filter(
      (name) => !(resuming && name in propertyBag && !(name in before)),
    )
    if (changed.length > 0) {
      throw new UpdateRefused('HEAD_CHANGED', 'This post changed since Auto-publish published it.', {
        changed,
        head: before,
      })
    }
  }
  if (!resuming) await setValues(item, propertyBag)
  await publishPatch(item)
  return { seedUid, head: readHead(item) }
}

/** The response for an UpdateRefused: 409 (404 for a missing post), with its code. */
export function updateRefusedResponse(err) {
  return {
    status: err.code === 'SEED_NOT_FOUND' ? 404 : 409,
    body: { error: err.message, code: err.code, ...err.extra },
  }
}
