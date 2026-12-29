/**
 * The preserved copy of a run's Publish (permapress 0264): a reproducible bag on Arweave, attested
 * on the Version by its attester with Seed 0.8.2's `anchorArchive`. Django calls `/anchor` after a
 * run seals and on its sweep; it keeps the anchor's state and decides when to try again. Nothing
 * here touches the Publish.
 */
import { ethers } from 'ethers'
import { signerError, signerErrorCode } from './errors.js'
import { landedReceipts, lookupNonceKey } from './nonceKey.js'

export const ATTESTED_EVENT =
  'event Attested(address indexed recipient, address indexed attester, bytes32 uid, bytes32 indexed schemaUID)'
export const EAS_GET_ATTESTATION =
  'function getAttestation(bytes32 uid) view returns ((bytes32 uid, bytes32 schema, uint64 time, uint64 expirationTime, uint64 revocationTime, bytes32 refUID, address recipient, address attester, bool revocable, bytes data))'

const attestedInterface = new ethers.Interface([ATTESTED_EVENT])
const attestedTopic = attestedInterface.getEvent('Attested').topicHash

// ArchiveExportError codes that mean "not yet": the indexer or the gateway hasn't caught up.
const RETRY_EXPORT_CODES = new Set(['not_synced', 'not_published', 'incomplete', 'chain_unavailable'])

/**
 * The EAS `Attested` events in `receipt` from `easAddress` whose attester is `attester`, in log
 * order. A bundler transaction can carry other accounts' UserOps, and any contract can emit an
 * event that looks like EAS's, so both are filtered.
 */
export function attestedFromReceipt(receipt, { easAddress, attester }) {
  const eas = easAddress.toLowerCase()
  const who = attester.toLowerCase()
  const out = []
  for (const log of receipt?.logs ?? []) {
    if (log.address?.toLowerCase() !== eas || log.topics?.[0] !== attestedTopic) continue
    const { args } = attestedInterface.parseLog(log)
    if (args.attester.toLowerCase() !== who) continue
    out.push({ uid: args.uid, schemaUid: args.schemaUID })
  }
  return out
}

/**
 * Every attestation the attester made in the Publish, which `anchorArchive` waits for so a
 * part-indexed Version is never bagged, and the Version among them. `receipts` holds each part's
 * transaction, part 1 first (Seed 0.8.3 sends a large publish in parts); the Version is read from
 * the last, which holds the Post.
 */
export function anchorInputs({ receipts, easAddress, attester, versionSchemaUid }) {
  const perPart = receipts.map((receipt) => attestedFromReceipt(receipt, { easAddress, attester }))
  const version = perPart
    .at(-1)
    .find((a) => a.schemaUid.toLowerCase() === versionSchemaUid.toLowerCase())
  if (!version) {
    throw new Error(`The publish transaction holds no Version attested by ${attester}`)
  }
  return { expectedAttestations: perPart.flat().map((a) => a.uid), versionUid: version.uid }
}

/** The answer for an anchor `anchorArchive` made or found. */
export function anchoredResponse(result) {
  return {
    status: 200,
    body: {
      outcome: 'anchored',
      anchorUid: result.uid,
      manifestTx: result.manifestTx,
      coveredUntil: result.coveredUntil,
      alreadyAnchored: result.alreadyAnchored,
    },
  }
}

/**
 * The answer for an error from `anchorArchive`, or a throw for a 500. Errors are matched by name and
 * code, so a second copy of the SDK's classes still counts. Django treats a 500 as a retry too.
 */
export function anchorErrorResponse(err) {
  // The grant was renewed or revoked and its KMS key disabled; no later try can sign. Checked
  // first: an interrupted anchor's resume is no use without the key.
  if (signerErrorCode(err) === 'KEY_SIGNER_KEY_GONE') {
    return { status: 200, body: { outcome: 'stopped', reason: 'key_gone' } }
  }
  // The signer's policy refused the anchor's UserOp (permapress 0319). The hour's spending budget
  // clears when the hour turns; any other rule refuses every later try the same way.
  if (signerErrorCode(err) === 'KEY_SIGNER_REFUSED') {
    const { rule } = signerError(err)
    if (rule === 'policy_budget') {
      // An anchor stopped after its uploads keeps them for the next try.
      const resume = err?.code === 'ARCHIVE_ANCHOR_INTERRUPTED' ? { resume: err.resume } : {}
      return { status: 200, body: { outcome: 'retry', code: 'KEY_SIGNER_BUDGET', error: err.message, ...resume } }
    }
    return { status: 200, body: { outcome: 'stopped', reason: 'signer_refused', rule } }
  }
  if (err?.name === 'ArchiveExportError' && RETRY_EXPORT_CODES.has(err.code)) {
    return { status: 200, body: { outcome: 'retry', code: err.code, error: err.message } }
  }
  if (err?.code === 'ARCHIVE_ANCHOR_INTERRUPTED') {
    // Uploads were paid for; the next try passes `resume` as resumeFrom and reuses them.
    return {
      status: 200,
      body: { outcome: 'retry', code: err.code, error: err.message, resume: err.resume },
    }
  }
  if (err?.code === 'ARCHIVE_ANCHOR_SCHEMA_NOT_REGISTERED') {
    return { status: 200, body: { outcome: 'stopped', reason: 'schema_missing' } }
  }
  throw err
}

/**
 * The runRef an anchor's signatures go out under: `anchor:<run id>:<anchor try>`, the run id read
 * from the run's nonce key (`run:<id>:<try>`). The key signer checks an `anchor:` runRef by every
 * rule but the nonce key until Seed's anchorArchive takes one (permapress 0319), so the prefix is
 * kept whatever Django sends.
 */
export function anchorRunRef(nonceKey, anchorTry) {
  const run = /^run:(\d+):\d+$/.exec(nonceKey)?.[1] ?? nonceKey
  return Number.isSafeInteger(anchorTry) && anchorTry > 0 ? `anchor:${run}:${anchorTry}` : `anchor:${run}`
}

const stopped = (reason) => ({ status: 200, body: { outcome: 'stopped', reason } })

/**
 * Anchors the Publish a run sealed under its nonce key. Every chain read and `anchor` (which wraps
 * `anchorArchive` with the run's wallet) is passed in.
 */
export async function runAnchor({
  seedUid,
  sender,
  nonceKey,
  fromBlock,
  easAddress,
  versionSchemaUid,
  resumeFrom,
  find,
  readHead,
  readReceipt,
  readIndexedTimes,
  isRevoked,
  anchor,
}) {
  const landed = await lookupNonceKey({ find, readHead, sender, nonceKey, fromBlock })
  // Seed reads EntryPoint's logs up to a block number viem caches for a few seconds, so a lookup
  // right after the seal can miss its UserOp: `needs_check` (key spent, no log), `none`, or
  // `partial` (the Post's part not read yet). They clear on a later try; a revert or another
  // seed's publish under the key never will.
  if (['none', 'needs_check', 'partial'].includes(landed.outcome)) {
    return { status: 200, body: { outcome: 'retry', code: 'publish_not_found' } }
  }
  if (landed.outcome !== 'sealed' || landed.seedUid.toLowerCase() !== seedUid.toLowerCase()) {
    return stopped('no_publish')
  }
  const receipts = await landedReceipts(landed, readReceipt)
  const { expectedAttestations, versionUid } = anchorInputs({
    receipts,
    easAddress,
    attester: sender,
    versionSchemaUid,
  })
  // exportArchive with an earlier asOf still succeeds after Unpublish, so this check is ours.
  if ((await isRevoked(seedUid)) || (await isRevoked(versionUid))) return stopped('unpublished')

  // Seed reads "as of" by the indexer's timeCreated, which trails the block's time by seconds on
  // easscan (and by the fork's clock gap on the twin). The bag's time is the last of this Publish's
  // attestations in that clock; with the block's time the Version wouldn't exist yet.
  const times = await readIndexedTimes(expectedAttestations)
  const asOf = Math.max(...expectedAttestations.map((uid) => times.get(uid.toLowerCase()) ?? NaN))
  if (!Number.isFinite(asOf)) return { status: 200, body: { outcome: 'retry', code: 'not_synced' } }

  let result
  try {
    result = await anchor({ asOf, expectedAttestations, resumeFrom })
  } catch (err) {
    return anchorErrorResponse(err)
  }
  return anchoredResponse(result)
}

/** Reads one attestation from the EAS contract by uid. */
export function attestationReader(provider, easAddress) {
  const eas = new ethers.Contract(easAddress, [EAS_GET_ATTESTATION], provider)
  return (uid) => eas.getAttestation(uid)
}

/**
 * runAnchor's reads: receipts and revocation from the chain over an ethers provider, and each
 * attestation's timeCreated from the EAS indexer Seed reads (`easGraphqlUrl`), keyed by lowercased uid.
 */
export function chainReads(provider, easAddress, easGraphqlUrl) {
  const readAttestation = attestationReader(provider, easAddress)
  return {
    readHead: () => provider.getBlockNumber(),
    readReceipt: (hash) => provider.getTransactionReceipt(hash),
    isRevoked: async (uid) => (await readAttestation(uid)).revocationTime > 0n,
    readIndexedTimes: async (uids) => {
      const res = await fetch(easGraphqlUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          query: 'query ($ids: [String!]) { attestations(where: { id: { in: $ids } }) { id timeCreated } }',
          variables: { ids: uids },
        }),
        signal: AbortSignal.timeout(30_000),
      })
      if (!res.ok) throw new Error(`EAS indexer answered ${res.status}`)
      const { data, errors } = await res.json()
      if (errors?.length) throw new Error(`EAS indexer: ${errors[0].message}`)
      return new Map((data?.attestations ?? []).map((a) => [a.id.toLowerCase(), Number(a.timeCreated)]))
    },
  }
}
