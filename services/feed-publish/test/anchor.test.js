import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ethers } from 'ethers'
import {
  ATTESTED_EVENT,
  anchorErrorResponse,
  anchorInputs,
  anchoredResponse,
  anchorRunRef,
  attestedFromReceipt,
  runAnchor,
} from '../src/anchor.js'
import { SignerKeyGone, SignerRefused } from '../src/remoteSigner.js'

const EAS = '0x4200000000000000000000000000000000000021'
const OTHER_CONTRACT = '0x00000000000000000000000000000000000000ee'
const MANAGED = '0x00000000000000000000000000000000000000bb'
const OTHER_ACCOUNT = '0x00000000000000000000000000000000000000cc'
const SEED_SCHEMA = `0x${'01'.repeat(32)}`
const VERSION_SCHEMA = `0x${'02'.repeat(32)}`
const PROPERTY_SCHEMA = `0x${'03'.repeat(32)}`
const SEED_UID = `0x${'11'.repeat(32)}`
const VERSION_UID = `0x${'12'.repeat(32)}`
const PROPERTY_UID = `0x${'13'.repeat(32)}`
const STRANGER_UID = `0x${'14'.repeat(32)}`
const TX = `0x${'aa'.repeat(32)}`
const BLOCK_TIME = 1_795_000_000
const RESUME = { tagmanifestSha256: 'ab'.repeat(32), transactions: { 'bagit.txt': 'tx-1' } }

const iface = new ethers.Interface([ATTESTED_EVENT])

function attestedLog(address, attester, uid, schema) {
  const { topics, data } = iface.encodeEventLog('Attested', [
    ethers.ZeroAddress,
    attester,
    uid,
    schema,
  ])
  return { address, topics, data }
}

const receipt = {
  blockNumber: 77,
  logs: [
    attestedLog(EAS, MANAGED, SEED_UID, SEED_SCHEMA),
    attestedLog(EAS, MANAGED, VERSION_UID, VERSION_SCHEMA),
    attestedLog(EAS, MANAGED, PROPERTY_UID, PROPERTY_SCHEMA),
    // Another account's UserOp in the same bundle, and a lookalike event from another contract.
    attestedLog(EAS, OTHER_ACCOUNT, STRANGER_UID, PROPERTY_SCHEMA),
    attestedLog(OTHER_CONTRACT, MANAGED, STRANGER_UID, PROPERTY_SCHEMA),
    { address: EAS, topics: [ethers.id('Other()')], data: '0x' },
  ],
}

test("the receipt's attestations are the Version attester's, from EAS only", () => {
  const found = attestedFromReceipt(receipt, { easAddress: EAS, attester: MANAGED.toUpperCase().replace('0X', '0x') })
  assert.deepEqual(
    found.map((a) => a.uid),
    [SEED_UID, VERSION_UID, PROPERTY_UID],
  )
  assert.equal(found[1].schemaUid, VERSION_SCHEMA)
})

test('the anchor waits for every one of them', () => {
  assert.deepEqual(
    anchorInputs({
      receipts: [receipt],
      easAddress: EAS,
      attester: MANAGED,
      versionSchemaUid: VERSION_SCHEMA,
    }),
    {
      expectedAttestations: [SEED_UID, VERSION_UID, PROPERTY_UID],
      versionUid: VERSION_UID,
    },
  )
})

test('a receipt with no Version from the attester is an error, not an anchor', () => {
  assert.throws(
    () =>
      anchorInputs({
        receipts: [receipt],
        easAddress: EAS,
        attester: OTHER_ACCOUNT,
        versionSchemaUid: VERSION_SCHEMA,
      }),
    /no Version/,
  )
})

test('an anchor answers with its uid and manifest', () => {
  assert.deepEqual(
    anchoredResponse({
      uid: '0xanchor',
      manifestTx: 'manifest-tx',
      coveredUntil: BLOCK_TIME,
      tagmanifestSha256: 'ff',
      alreadyAnchored: true,
    }),
    {
      status: 200,
      body: {
        outcome: 'anchored',
        anchorUid: '0xanchor',
        manifestTx: 'manifest-tx',
        coveredUntil: BLOCK_TIME,
        alreadyAnchored: true,
      },
    },
  )
})

function exportError(code) {
  const err = new Error(`export: ${code}`)
  err.name = 'ArchiveExportError'
  err.code = code
  return err
}

test('export errors that clear with time are retries', () => {
  for (const code of ['not_synced', 'not_published', 'incomplete', 'chain_unavailable']) {
    assert.deepEqual(anchorErrorResponse(exportError(code)), {
      status: 200,
      body: { outcome: 'retry', code, error: `export: ${code}` },
    })
  }
})

test('an interrupted anchor is a retry that carries its resume back', () => {
  const err = new Error('anchorArchive stopped after uploading: boom')
  err.name = 'ArchiveAnchorInterruptedError'
  err.code = 'ARCHIVE_ANCHOR_INTERRUPTED'
  err.resume = RESUME
  const { status, body } = anchorErrorResponse(err)
  assert.equal(status, 200)
  assert.equal(body.outcome, 'retry')
  assert.equal(body.code, 'ARCHIVE_ANCHOR_INTERRUPTED')
  assert.deepEqual(body.resume, RESUME)
})

test('a missing anchor schema stops', () => {
  const err = new Error('schema')
  err.code = 'ARCHIVE_ANCHOR_SCHEMA_NOT_REGISTERED'
  assert.deepEqual(anchorErrorResponse(err), {
    status: 200,
    body: { outcome: 'stopped', reason: 'schema_missing' },
  })
})

test('a key the signer no longer has stops, wrapped or not', () => {
  const wrapped = new Error('UserOp signing failed', { cause: new SignerKeyGone() })
  const interrupted = new Error('anchorArchive stopped after uploading', { cause: new SignerKeyGone() })
  interrupted.code = 'ARCHIVE_ANCHOR_INTERRUPTED'
  interrupted.resume = RESUME
  for (const err of [new SignerKeyGone(), wrapped, interrupted]) {
    assert.deepEqual(anchorErrorResponse(err), {
      status: 200,
      body: { outcome: 'stopped', reason: 'key_gone' },
    })
  }
})

test('over the signer’s spending budget retries with KEY_SIGNER_BUDGET, keeping paid uploads', () => {
  const plain = anchorErrorResponse(new SignerRefused('policy_budget'))
  assert.equal(plain.body.outcome, 'retry')
  assert.equal(plain.body.code, 'KEY_SIGNER_BUDGET')
  assert.equal(plain.body.resume, undefined)
  const interrupted = new Error('anchorArchive stopped after uploading', { cause: new SignerRefused('policy_budget') })
  interrupted.code = 'ARCHIVE_ANCHOR_INTERRUPTED'
  interrupted.resume = RESUME
  const kept = anchorErrorResponse(interrupted)
  assert.equal(kept.body.code, 'KEY_SIGNER_BUDGET')
  assert.deepEqual(kept.body.resume, RESUME)
})

test('any other signer refusal stops the anchor as signer_refused', () => {
  const wrapped = new Error('UserOp signing failed', { cause: new SignerRefused('policy_call') })
  for (const err of [new SignerRefused('policy_call'), wrapped]) {
    assert.deepEqual(anchorErrorResponse(err), {
      status: 200,
      body: { outcome: 'stopped', reason: 'signer_refused', rule: 'policy_call' },
    })
  }
})

test('an anchor’s runRef names the run and the anchor try under anchor:', () => {
  assert.equal(anchorRunRef('run:51:2', 3), 'anchor:51:3')
  assert.equal(anchorRunRef('run:51:2', undefined), 'anchor:51')
  assert.equal(anchorRunRef('run:51:2', 0), 'anchor:51')
  assert.equal(anchorRunRef('odd-key', 1), 'anchor:odd-key:1')
})

test('anything else is thrown for a 500', () => {
  const err = new Error('upload API refused')
  assert.throws(() => anchorErrorResponse(err), /upload API refused/)
  const other = exportError('unpublished_changes')
  assert.throws(() => anchorErrorResponse(other), /unpublished_changes/)
})

function deps(overrides = {}) {
  const calls = { anchor: [] }
  return {
    calls,
    args: {
      seedUid: SEED_UID,
      sender: MANAGED,
      nonceKey: 'run:7:1',
      fromBlock: 10n,
      easAddress: EAS,
      versionSchemaUid: VERSION_SCHEMA,
      resumeFrom: RESUME,
      find: async () => ({
        sequence: 1n,
        userOp: { transactionHash: TX, success: true, seedUids: [SEED_UID] },
      }),
      readReceipt: async (hash) => {
        assert.equal(hash, TX)
        return receipt
      },
      // The indexer's clock, a few seconds after the block's; Seed reads "as of" in it.
      readIndexedTimes: async (uids) =>
        new Map(uids.map((uid, i) => [uid.toLowerCase(), BLOCK_TIME + 4 + i])),
      isRevoked: async () => false,
      anchor: async (options) => {
        calls.anchor.push(options)
        return {
          uid: '0xanchor',
          manifestTx: 'm',
          coveredUntil: BLOCK_TIME,
          tagmanifestSha256: 'ff',
          alreadyAnchored: false,
        }
      },
      ...overrides,
    },
  }
}

test("the run's publish is anchored as of its last indexed attestation, with what it attested", async () => {
  const { calls, args } = deps()
  const { status, body } = await runAnchor(args)
  assert.equal(status, 200)
  assert.equal(body.outcome, 'anchored')
  assert.deepEqual(calls.anchor, [
    {
      asOf: BLOCK_TIME + 6,
      expectedAttestations: [SEED_UID, VERSION_UID, PROPERTY_UID],
      resumeFrom: RESUME,
    },
  ])
})

test('a revert under the key, or another seed, stops without anchoring', async () => {
  for (const found of [
    { sequence: 1n, userOp: { transactionHash: TX, success: false } },
    { sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [STRANGER_UID] } },
  ]) {
    const { calls, args } = deps({ find: async () => found })
    assert.deepEqual(await runAnchor(args), {
      status: 200,
      body: { outcome: 'stopped', reason: 'no_publish' },
    })
    assert.equal(calls.anchor.length, 0)
  }
})

test('a revoked seed or Version stops without anchoring', async () => {
  for (const revokedUid of [SEED_UID, VERSION_UID]) {
    const { calls, args } = deps({ isRevoked: async (uid) => uid === revokedUid })
    assert.deepEqual(await runAnchor(args), {
      status: 200,
      body: { outcome: 'stopped', reason: 'unpublished' },
    })
    assert.equal(calls.anchor.length, 0)
  }
})

test('a missing receipt is thrown, for Django to try again', async () => {
  const { args } = deps({ readReceipt: async () => null })
  await assert.rejects(runAnchor(args), /receipt/)
})

test('a publish the logs do not show yet is a retry, not a stop', async () => {
  // Seed 0.8.2 reads logs up to a block number viem cached a moment earlier, so a lookup right
  // after the seal can see the key spent and its UserOp missing (needs_check), or nothing (none).
  // A split publish whose Post's part isn't read yet is the same (partial).
  const part1 = { transactionHash: TX, success: true, seedUids: [] }
  for (const found of [
    { sequence: 1n },
    { sequence: 0n },
    { sequence: 1n, userOp: part1, parts: [{ part: 1, sequence: 1n, userOp: part1 }] },
  ]) {
    const { calls, args } = deps({ find: async () => found })
    const { status, body } = await runAnchor(args)
    assert.equal(status, 200)
    assert.equal(body.outcome, 'retry')
    assert.equal(body.code, 'publish_not_found')
    assert.equal(calls.anchor.length, 0)
  }
})

test('an attestation the indexer has not reported yet is a retry', async () => {
  const { calls, args } = deps({
    readIndexedTimes: async () => new Map([[SEED_UID, BLOCK_TIME + 4]]),
  })
  const { body } = await runAnchor(args)
  assert.deepEqual(body, { outcome: 'retry', code: 'not_synced' })
  assert.equal(calls.anchor.length, 0)
})

test('a split publish waits for every part’s attestations and takes the Version from the last', async () => {
  const TX1 = `0x${'a1'.repeat(32)}`
  const IMAGE_UID = `0x${'15'.repeat(32)}`
  const IMAGE_VERSION_UID = `0x${'16'.repeat(32)}`
  const part1Receipt = {
    blockNumber: 76,
    logs: [
      attestedLog(EAS, MANAGED, IMAGE_UID, SEED_SCHEMA),
      attestedLog(EAS, MANAGED, IMAGE_VERSION_UID, VERSION_SCHEMA),
    ],
  }
  const part1 = { transactionHash: TX1, success: true, seedUids: [] }
  const part2 = { transactionHash: TX, success: true, seedUids: [SEED_UID], seedUid: SEED_UID }
  const read = []
  const { calls, args } = deps({
    find: async () => ({
      sequence: 1n,
      userOp: part1,
      parts: [
        { part: 1, sequence: 1n, userOp: part1 },
        { part: 2, sequence: 1n, userOp: part2 },
      ],
    }),
    readReceipt: async (hash) => {
      read.push(hash)
      return hash === TX1 ? part1Receipt : receipt
    },
    isRevoked: async (uid) => {
      assert.notEqual(uid, IMAGE_VERSION_UID)
      return false
    },
  })
  const { body } = await runAnchor(args)
  assert.equal(body.outcome, 'anchored')
  assert.deepEqual(read, [TX1, TX])
  assert.deepEqual(calls.anchor[0].expectedAttestations, [
    IMAGE_UID,
    IMAGE_VERSION_UID,
    SEED_UID,
    VERSION_UID,
    PROPERTY_UID,
  ])
})
