import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  landedOutcome,
  lookupNonceKey,
  parseModelName,
  parseNonceKeyRequest,
  publishUnderKey,
} from '../src/nonceKey.js'
import { publishErrorResponse } from '../src/errors.js'

const SENDER = '0x00000000000000000000000000000000000000bb'
const TX = `0x${'aa'.repeat(32)}`
const UID = `0x${'11'.repeat(32)}`

function nonceKeyError(code) {
  const err = new Error(`nonce key: ${code}`)
  err.name = 'PublishNonceKeyError'
  err.code = code
  return err
}

test('a request names its key and the block before its first try', () => {
  assert.deepEqual(parseNonceKeyRequest({ nonceKey: 'run:7:1', fromBlock: 123 }), {
    nonceKey: 'run:7:1',
    fromBlock: 123n,
  })
  assert.deepEqual(parseNonceKeyRequest({ nonceKey: 'run:7:1', fromBlock: '99999999999999999999' }), {
    nonceKey: 'run:7:1',
    fromBlock: 99999999999999999999n,
  })
  assert.equal(parseNonceKeyRequest({ fromBlock: 1 }).error, 'Missing nonceKey')
  assert.equal(parseNonceKeyRequest({ nonceKey: ' ', fromBlock: 1 }).error, 'Missing nonceKey')
  assert.equal(parseNonceKeyRequest({ nonceKey: 'run:7:1' }).error, 'Missing fromBlock')
  assert.equal(parseNonceKeyRequest({ nonceKey: 'run:7:1', fromBlock: -1 }).error, 'Missing fromBlock')
  assert.equal(parseNonceKeyRequest({ nonceKey: 'run:7:1', fromBlock: 1.5 }).error, 'Missing fromBlock')
})

test('nothing landed: the key is still usable', () => {
  assert.deepEqual(landedOutcome({ sequence: 0n }), { outcome: 'none' })
})

test('a landed success with one Post is sealed with its uid', () => {
  assert.deepEqual(
    landedOutcome({
      sequence: 1n,
      userOp: { transactionHash: TX, success: true, seedUids: [UID], seedUid: UID },
    }),
    { outcome: 'sealed', seedUid: UID, transactionHash: TX, transactionHashes: [TX] },
  )
})

test('a landed revert spent the key and attested nothing', () => {
  assert.deepEqual(landedOutcome({ sequence: 1n, userOp: { transactionHash: TX, success: false } }), {
    outcome: 'reverted',
    transactionHash: TX,
  })
})

test('several Posts under one key go to a person, never a pick', () => {
  const other = `0x${'22'.repeat(32)}`
  const out = landedOutcome({
    sequence: 1n,
    userOp: { transactionHash: TX, success: true, seedUids: [UID, other] },
  })
  assert.equal(out.outcome, 'needs_check')
  assert.deepEqual(out.seedUids, [UID, other])
  assert.equal(out.seedUid, undefined)
  assert.match(out.error, /2 new Posts/)
})

test('a success with no new Post is a split publish whose Post part has not landed', () => {
  const out = landedOutcome({ sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [] } })
  assert.equal(out.outcome, 'partial')
  assert.equal(out.partsLanded, 1)
  assert.equal(out.transactionHash, TX)
  assert.match(out.error, /Part 1 .* not the part with the Post/)
})

test('a spent key whose UserOp is before fromBlock goes to a person', () => {
  const out = landedOutcome({ sequence: 1n })
  assert.equal(out.outcome, 'needs_check')
  assert.match(out.error, /block saved/)
})

const TX1 = `0x${'a1'.repeat(32)}`
const TX2 = `0x${'a2'.repeat(32)}`

function split(...userOps) {
  return {
    sequence: 1n,
    userOp: userOps[0],
    parts: userOps.map((userOp, i) => ({ part: i + 1, sequence: 1n, userOp })),
  }
}

test('a split publish is sealed by the Post in its last part', () => {
  const out = landedOutcome(
    split(
      { transactionHash: TX1, success: true, seedUids: [] },
      { transactionHash: TX2, success: true, seedUids: [UID], seedUid: UID },
    ),
  )
  assert.deepEqual(out, {
    outcome: 'sealed',
    seedUid: UID,
    transactionHash: TX2,
    transactionHashes: [TX1, TX2],
  })
})

test('earlier parts landed without the Post: partial, never sealed or failed', () => {
  const out = landedOutcome(
    split(
      { transactionHash: TX1, success: true, seedUids: [] },
      { transactionHash: TX2, success: true, seedUids: [] },
    ),
  )
  assert.equal(out.outcome, 'partial')
  assert.equal(out.partsLanded, 2)
  assert.equal(out.seedUid, undefined)
  assert.deepEqual(out.transactionHashes, [TX1, TX2])
  assert.match(out.error, /Parts 1 to 2/)
})

test('part 1’s userOp alone (the 0.8.2 reading) would not seal a split publish', () => {
  // Part 1 holds related seeds, never the Post; reading found.userOp would see no Post.
  const found = split(
    { transactionHash: TX1, success: true, seedUids: [] },
    { transactionHash: TX2, success: true, seedUids: [UID] },
  )
  assert.equal(found.userOp.transactionHash, TX1)
  assert.equal(landedOutcome(found).seedUid, UID)
})

test('a later part that reverted after earlier ones landed goes to a person', () => {
  const out = landedOutcome(
    split(
      { transactionHash: TX1, success: true, seedUids: [] },
      { transactionHash: TX2, success: false },
    ),
  )
  assert.equal(out.outcome, 'needs_check')
  assert.equal(out.transactionHash, TX2)
  assert.match(out.error, /Part 2 .* reverted/)
})

test('a Post in a part before the last goes to a person', () => {
  const out = landedOutcome(
    split(
      { transactionHash: TX1, success: true, seedUids: [UID] },
      { transactionHash: TX2, success: true, seedUids: [] },
    ),
  )
  assert.equal(out.outcome, 'needs_check')
  assert.deepEqual(out.seedUids, [UID])
})

test('a part whose UserOp is before fromBlock goes to a person', () => {
  const found = split({ transactionHash: TX1, success: true, seedUids: [] })
  found.parts.push({ part: 2, sequence: 1n })
  assert.equal(landedOutcome(found).outcome, 'needs_check')
})

test('a fromBlock past Seed’s maxBlocks reads the keys again from the head', async () => {
  const calls = []
  const answers = [{ sequence: 0n, parts: [] }, { sequence: 1n, parts: [{ part: 1, sequence: 1n }] }]
  for (const answer of answers) {
    calls.length = 0
    const find = async (params) => {
      calls.push(params.fromBlock)
      if (params.fromBlock === 40n) throw new RangeError('fromBlock 40 is 2000000 blocks behind')
      return answer
    }
    const out = await lookupNonceKey({
      find,
      readHead: async () => 2_000_040,
      sender: SENDER,
      nonceKey: 'run:7:2',
      fromBlock: 40n,
    })
    assert.deepEqual(calls, [40n, 2_000_040n])
    // Nothing landed is still none; something that landed can't be read cheaply.
    assert.equal(out.outcome, answer.sequence === 0n ? 'none' : 'needs_check')
  }
})

test('any other lookup error is thrown', async () => {
  const err = new Error('rpc down')
  await assert.rejects(
    lookupNonceKey({
      find: async () => {
        throw err
      },
      readHead: async () => assert.fail('no head read'),
      sender: SENDER,
      nonceKey: 'run:7:2',
      fromBlock: 40n,
    }),
    err,
  )
})

test('the lookup asks for Post uids from the run’s sender and block', async () => {
  const calls = []
  const find = async (params) => {
    calls.push(params)
    return { sequence: 0n }
  }
  const out = await lookupNonceKey({ find, sender: SENDER, nonceKey: 'run:7:2', fromBlock: 40n })
  assert.deepEqual(out, { outcome: 'none' })
  assert.deepEqual(calls, [{ sender: SENDER, nonceKey: 'run:7:2', fromBlock: 40n, modelName: 'Post' }])
})

test('a request may publish a Post or an Identity, and nothing else', () => {
  assert.deepEqual(parseModelName({}), { modelName: 'Post' })
  assert.deepEqual(parseModelName({ modelName: 'Identity' }), { modelName: 'Identity' })
  for (const modelName of ['Publication', 'identity', '', 1, {}]) {
    assert.equal(parseModelName({ modelName }).error, 'modelName must be Post or Identity')
  }
})

test('a spent stand-in key is looked up by Identity, so its landed uid seals it', async () => {
  const calls = []
  const { status, body } = await publishUnderKey({
    publish: async () => {
      throw nonceKeyError('NONCE_KEY_SPENT')
    },
    find: async (params) => {
      calls.push(params.modelName)
      return {
        sequence: 1n,
        parts: [{ part: 1, sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [UID] } }],
      }
    },
    sender: SENDER,
    nonceKey: 'stand-in:3:1',
    fromBlock: 40n,
    modelName: 'Identity',
  })
  assert.equal(status, 200)
  assert.equal(body.seedUid, UID)
  assert.deepEqual(calls, ['Identity'])
})

test('a fresh publish under the key is a 200 sealed', async () => {
  const find = async () => assert.fail('no lookup for a fresh publish')
  const answer = await publishUnderKey({
    publish: async () => ({ seedUid: UID }),
    find,
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
  })
  assert.deepEqual(answer, { status: 200, body: { outcome: 'sealed', seedUid: UID } })
})

test('a fresh seal answers bytesSent', async () => {
  const answer = await publishUnderKey({
    publish: async () => ({ seedUid: UID }),
    find: async () => assert.fail('no lookup for a fresh publish'),
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
    bytesSent: 1234,
  })
  assert.deepEqual(answer, { status: 200, body: { outcome: 'sealed', seedUid: UID, bytesSent: 1234 } })
})

test('a spent key answers without bytesSent', async () => {
  const answer = await publishUnderKey({
    publish: async () => {
      throw nonceKeyError('NONCE_KEY_SPENT')
    },
    find: async () => ({ sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [UID] } }),
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
    bytesSent: 1234,
  })
  assert.equal(answer.status, 200)
  assert.equal('bytesSent' in answer.body, false)
})

test('a spent key that sealed answers 200 with the landed Seed uid', async () => {
  const answer = await publishUnderKey({
    publish: async () => {
      throw nonceKeyError('NONCE_KEY_SPENT')
    },
    find: async () => ({ sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [UID] } }),
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
  })
  assert.deepEqual(answer, {
    status: 200,
    body: {
      outcome: 'sealed',
      seedUid: UID,
      transactionHash: TX,
      transactionHashes: [TX],
      code: 'NONCE_KEY_SPENT',
      alreadyLanded: true,
    },
  })
})

test('a spent key that reverted answers 409 reverted', async () => {
  const answer = await publishUnderKey({
    publish: async () => {
      throw nonceKeyError('NONCE_KEY_SPENT')
    },
    find: async () => ({ sequence: 1n, userOp: { transactionHash: TX, success: false } }),
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
  })
  assert.equal(answer.status, 409)
  assert.equal(answer.body.outcome, 'reverted')
  assert.equal(answer.body.code, 'NONCE_KEY_SPENT')
})

test('a spent key with parts landed and no rows here is held for a person, not partial', async () => {
  const answer = await publishUnderKey({
    publish: async () => {
      throw nonceKeyError('NONCE_KEY_SPENT')
    },
    find: async () => ({ sequence: 1n, userOp: { transactionHash: TX, success: true, seedUids: [] } }),
    sender: SENDER,
    nonceKey: 'run:7:1',
    fromBlock: 40n,
  })
  assert.equal(answer.status, 409)
  assert.equal(answer.body.outcome, 'needs_check')
  assert.equal(answer.body.partsLanded, undefined)
  assert.deepEqual(answer.body.transactionHashes, [TX])
  assert.match(answer.body.error, /Part 1 .* can’t send the rest/)
})

test('any other publish failure is thrown for publishErrorResponse', async () => {
  const err = nonceKeyError('NONCE_KEY_NOT_PINNED')
  await assert.rejects(
    publishUnderKey({
      publish: async () => {
        throw err
      },
      find: async () => assert.fail('no lookup'),
      sender: SENDER,
      nonceKey: 'run:7:1',
      fromBlock: 40n,
    }),
    err,
  )
})

test('an unpinned wallet or a direct EAS publish is our bug: 500 with the code', () => {
  for (const code of ['NONCE_KEY_NOT_PINNED', 'NONCE_KEY_DIRECT_EAS']) {
    const { status, body } = publishErrorResponse(nonceKeyError(code))
    assert.equal(status, 500)
    assert.equal(body.code, code)
  }
})

test('a send without the key is our bug, held for a person with its hash', async () => {
  const { PublishNonceKeyError } = await import('@seedprotocol/publish')
  const err = new PublishNonceKeyError('sent without key', 'NONCE_KEY_UNUSED', 'run:7:1', SENDER, TX)
  const { status, body } = publishErrorResponse(err)
  assert.equal(status, 500)
  assert.equal(body.code, 'NONCE_KEY_UNUSED')
  // Django holds a needs_check run for Support instead of letting Try again send a second Post.
  assert.equal(body.outcome, 'needs_check')
  assert.equal(body.transactionHash, TX)
  assert.match(body.error, new RegExp(TX))
})

test('an attestation whose outcome is unknown is its own outcome, not a failed post', () => {
  const err = new Error('attempt open for seed abc')
  err.code = 'ATTESTATION_OUTCOME_UNKNOWN'
  const { status, body } = publishErrorResponse(err)
  assert.equal(status, 502)
  assert.equal(body.outcome, 'unknown')
  assert.equal(body.code, 'ATTESTATION_OUTCOME_UNKNOWN')
  assert.doesNotMatch(body.error, /abc/)
})

test('the SDK’s own PublishNonceKeyError is recognised by code', async () => {
  const { PublishNonceKeyError } = await import('@seedprotocol/publish')
  const { status, body } = publishErrorResponse(
    new PublishNonceKeyError('not pinned', 'NONCE_KEY_NOT_PINNED', 'run:7:1', SENDER),
  )
  assert.equal(status, 500)
  assert.equal(body.code, 'NONCE_KEY_NOT_PINNED')
})
