import { test } from 'node:test'
import assert from 'node:assert/strict'
import { ethers } from 'ethers'
import { createClient } from '@libsql/client'
import { drizzle } from 'drizzle-orm/libsql'
import { metadata } from '@seedprotocol/sdk'
import { ATTESTED_EVENT } from '../src/anchor.js'
import {
  clearUnsentEdits,
  headDifference,
  parseUpdateRequest,
  patchesPost,
  readHead,
  startUpdate,
  updatePost,
  UpdateRefused,
  updateRefusedResponse,
} from '../src/update.js'
import { lookupNonceKey, publishUnderKey } from '../src/nonceKey.js'

const SEED = `0x${'aa'.repeat(32)}`
const A = `0x${'01'.repeat(32)}`
const B = `0x${'02'.repeat(32)}`
const C = `0x${'03'.repeat(32)}`
const ZERO = `0x${'00'.repeat(32)}`

function post({ title = A, html = B, revoked = false } = {}) {
  const item = {
    isRevoked: revoked,
    properties: [
      { propertyName: 'title', uid: title },
      { propertyName: 'html', uid: html },
      { propertyName: 'summary', uid: ZERO },
      { propertyName: 'slug', uid: undefined },
    ],
    allProperties: {},
  }
  return item
}

test('a head is the attested properties, placeholders left out', () => {
  assert.deepEqual(readHead(post()), { title: A, html: B })
})

test('heads differ by any property attested again, added or gone', () => {
  assert.deepEqual(headDifference({ title: A, html: B }, { title: A, html: B }), [])
  assert.deepEqual(headDifference({ title: A, html: B }, { title: C, html: B }), ['title'])
  assert.deepEqual(headDifference({ title: A }, { title: A, summary: C }), ['summary'])
  assert.deepEqual(headDifference({ title: A.toUpperCase().replace('0X', '0x') }, { title: A }), [])
})

test('an update names its post, its values and the head it expects', () => {
  const ok = { seedUid: SEED, propertyBag: { title: 'New' }, expectHead: { title: A } }
  assert.deepEqual(parseUpdateRequest(ok), { ...ok, overrideHead: false })
  assert.equal(parseUpdateRequest({ ...ok, seedUid: '0x12' }).error, 'Missing seedUid')
  assert.equal(parseUpdateRequest({ ...ok, propertyBag: {} }).error, 'Nothing to update')
  assert.equal(parseUpdateRequest({ ...ok, expectHead: undefined }).error, 'Missing expectHead')
  assert.deepEqual(
    parseUpdateRequest({ seedUid: SEED, propertyBag: { title: 'New' }, overrideHead: true }),
    { seedUid: SEED, propertyBag: { title: 'New' }, expectHead: null, overrideHead: true },
  )
})

function deps(item, calls, { recorded = false } = {}) {
  return {
    hasRecordedPart: async () => recorded,
    clearUnsent: async (found) => {
      calls.push(['clear'])
      return found
    },
    loadPost: async (uid) => {
      calls.push(['load', uid])
      return item
    },
    setValues: async (_item, bag) => {
      calls.push(['set', bag])
    },
    publishPatch: async (target) => {
      calls.push(['publish'])
      target.properties[0].uid = C
    },
  }
}

test('an unchanged head publishes the patch and reports the new head', async () => {
  const calls = []
  const result = await updatePost(deps(post(), calls), {
    seedUid: SEED,
    propertyBag: { title: 'Fixed' },
    expectHead: { title: A, html: B },
  })
  assert.deepEqual(calls, [['load', SEED], ['clear'], ['set', { title: 'Fixed' }], ['publish']])
  assert.deepEqual(result, { seedUid: SEED, head: { title: C, html: B } })
})

test('a post edited since sends nothing and says which properties moved', async () => {
  const calls = []
  await assert.rejects(
    updatePost(deps(post({ html: C }), calls), {
      seedUid: SEED,
      propertyBag: { title: 'Fixed' },
      expectHead: { title: A, html: B },
    }),
    (err) => {
      assert.ok(err instanceof UpdateRefused)
      assert.equal(err.code, 'HEAD_CHANGED')
      assert.deepEqual(err.extra.changed, ['html'])
      assert.deepEqual(updateRefusedResponse(err).status, 409)
      return true
    },
  )
  assert.deepEqual(calls, [['load', SEED], ['clear']])
})

test('the owner overriding skips the head check', async () => {
  const calls = []
  await updatePost(deps(post({ html: C }), calls), {
    seedUid: SEED,
    propertyBag: { title: 'Fixed' },
    expectHead: null,
  })
  assert.deepEqual(calls.at(-1), ['publish'])
})

test('an unpublished post is never updated, override or not', async () => {
  const calls = []
  await assert.rejects(
    updatePost(deps(post({ revoked: true }), calls), {
      seedUid: SEED,
      propertyBag: { title: 'Fixed' },
      expectHead: null,
    }),
    (err) => err.code === 'UNPUBLISHED',
  )
  assert.deepEqual(calls, [['load', SEED], ['clear']])
})

test('a post not on EAS is a 404', async () => {
  const err = await updatePost(deps(undefined, []), {
    seedUid: SEED,
    propertyBag: { title: 'x' },
    expectHead: null,
  }).catch((e) => e)
  assert.equal(err.code, 'SEED_NOT_FOUND')
  assert.equal(updateRefusedResponse(err).status, 404)
})

test('an update with a part on chain sends the rest without setting its values again', async () => {
  // `title` waits to go out, so it has no uid; `html` moved under the update.
  const request = {
    seedUid: SEED,
    propertyBag: { title: 'Fixed' },
    expectHead: { title: A, html: B },
  }
  const calls = []
  await updatePost(deps(post({ title: '' }), calls, { recorded: true }), request)
  assert.deepEqual(calls, [['load', SEED], ['publish']])
  await assert.rejects(
    updatePost(deps(post({ title: '', html: C }), [], { recorded: true }), request),
    (err) => err.code === 'HEAD_CHANGED' && err.extra.changed.join() === 'html',
  )
})

const lookup = (parts, patches) =>
  lookupNonceKey({
    find: async () => ({ sequence: BigInt(parts.length ? 1 : 0), parts }),
    sender: '0xs',
    nonceKey: 'update:1:1',
    fromBlock: 1n,
    kind: 'update',
    seedUid: SEED,
    patchesPost: async (hash) => patches.includes(hash),
  })
const part = (n, userOp = {}) => ({
  part: n,
  sequence: 1n,
  userOp: { success: true, seedUids: [], transactionHash: `0xt${n}`, ...userOp },
})

test('an update is sealed only once a part with the post’s own properties landed', async () => {
  assert.equal((await lookup([], [])).outcome, 'none')
  const one = await lookup([part(1)], ['0xt1'])
  assert.equal(one.outcome, 'sealed')
  assert.equal(one.seedUid, SEED)
  // Part 1 held only files: the post still shows the old text.
  assert.equal((await lookup([part(1)], [])).outcome, 'partial')
  const two = await lookup([part(1), part(2)], ['0xt2'])
  assert.equal(two.outcome, 'sealed')
  assert.deepEqual(two.transactionHashes, ['0xt1', '0xt2'])
})

test('an update key that reverted, or attested a new Post, is never sealed', async () => {
  assert.equal((await lookup([part(1, { success: false })], ['0xt1'])).outcome, 'reverted')
  assert.equal((await lookup([part(1, { seedUids: [A] })], ['0xt1'])).outcome, 'needs_check')
  assert.equal(
    (await lookup([part(1), part(2, { success: false })], ['0xt1'])).outcome,
    'needs_check',
  )
})

const EAS = `0x${'ea'.repeat(20)}`
const ACCOUNT = `0x${'ac'.repeat(20)}`
const VERSION = `0x${'0e'.repeat(32)}`

function attested(uid, { from = EAS, attester = ACCOUNT } = {}) {
  const iface = new ethers.Interface([ATTESTED_EVENT])
  return { address: from, ...iface.encodeEventLog('Attested', [ACCOUNT, attester, uid, C]) }
}

const patches = (logs, refs) =>
  patchesPost({
    transactionHash: '0xt',
    seedUid: SEED,
    attester: ACCOUNT,
    easAddress: EAS,
    readReceipt: async () => logs && { logs },
    readAttestation: async (uid) => ({ uid: refs[uid] ? uid : ZERO, refUID: refs[uid] ?? ZERO }),
  })

test('a transaction patched the post when it attested onto one of its versions', async () => {
  assert.equal(await patches([attested(A)], { [A]: VERSION, [VERSION]: SEED }), true)
  // Another seed's version, and a new seed's own attestation.
  assert.equal(await patches([attested(A)], { [A]: VERSION, [VERSION]: B }), false)
  assert.equal(await patches([attested(A)], { [A]: ZERO }), false)
  // Another account's attestation in the same bundle.
  const other = attested(A, { attester: EAS })
  assert.equal(await patches([other], { [A]: VERSION, [VERSION]: SEED }), false)
})

test('a transaction the chain can’t show yet is an error, not a no', async () => {
  await assert.rejects(patches(null, {}), /No receipt yet/)
  await assert.rejects(patches([attested(A)], {}), /No attestation yet/)
})

test('values an earlier try never sent are deleted; attested ones and other posts stay', async () => {
  const client = createClient({ url: ':memory:' })
  const db = drizzle(client)
  const columns = Object.values(metadata)
    .filter((c) => c && typeof c === 'object' && typeof c.name === 'string' && c.getSQLType)
    .map((c) => `"${c.name}" ${c.getSQLType()}`)
  await client.execute(`CREATE TABLE metadata (${columns.join(', ')})`)
  await db.insert(metadata).values([
    { localId: 'attested', seedLocalId: 'post', uid: A },
    { localId: 'synced-file', seedLocalId: 'post', derivedFromUid: B },
    { localId: 'unsent', seedLocalId: 'post', uid: null },
    { localId: 'unsent-zero', seedLocalId: 'post', uid: ZERO },
    { localId: 'other-post', seedLocalId: 'other', uid: null },
  ])
  assert.equal(await clearUnsentEdits(db, metadata, 'post'), 2)
  const left = await db.select({ id: metadata.localId }).from(metadata)
  assert.deepEqual(left.map((r) => r.id).sort(), ['attested', 'other-post', 'synced-file'])
  client.close()
})

test('an update waits for an open send to settle, and says why it didn’t start', async () => {
  const calls = []
  const manager = (blocker, settled, proc) => ({
    publishBlocker: async () => blocker,
    settleAttestationAttempt: async () => {
      calls.push('settle')
      return settled
    },
    createPublish: async () => {
      calls.push('create')
      return proc
    },
  })
  const start = (m) =>
    startUpdate({ manager: m, item: { seedLocalId: 'p' }, managedAddress: '0xm', wallet: {}, options: {} })
  assert.equal(await start(manager('attempt_open', { status: 'recorded' }, 'proc')), 'proc')
  assert.deepEqual(calls, ['settle', 'create'])
  await assert.rejects(start(manager('attempt_open', { status: 'unknown' }, 'proc')), {
    code: 'ATTESTATION_OUTCOME_UNKNOWN',
  })
  await assert.rejects(start(manager('running', null, undefined)), /publish blocker: running/)
})

test('a publish reports the head beside the seed', async () => {
  const answer = await publishUnderKey({
    publish: async () => ({ seedUid: SEED, head: { title: A } }),
    find: async () => {
      throw new Error('not asked')
    },
    sender: '0xs',
    nonceKey: 'update:1:1',
    fromBlock: 1n,
  })
  assert.deepEqual(answer, { status: 200, body: { outcome: 'sealed', seedUid: SEED, head: { title: A } } })
})
