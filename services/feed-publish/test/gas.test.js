import { test } from 'node:test'
import assert from 'node:assert/strict'
import { AbiCoder, id, zeroPadValue } from 'ethers'
import { MANAGED_ACCOUNT_ENTRY_POINT } from '../src/chain.js'
import { gasForLanded, gasUnderKey, USER_OPERATION_EVENT_TOPIC } from '../src/gas.js'
import { landedOutcome } from '../src/nonceKey.js'

const ENTRY_POINT = MANAGED_ACCOUNT_ENTRY_POINT
const ENTRY_POINT_V07 = '0x0000000071727De22E5E9d8BAf0edAc6f37da032'
const SENDER = '0x1111111111111111111111111111111111111111'
const OTHER = '0x2222222222222222222222222222222222222222'

function userOpEvent(sender, actualGasUsed, address = ENTRY_POINT) {
  const data = AbiCoder.defaultAbiCoder().encode(
    ['uint256', 'bool', 'uint256', 'uint256'],
    [1n, true, 10n, actualGasUsed],
  )
  return {
    address,
    topics: [USER_OPERATION_EVENT_TOPIC, id('op'), zeroPadValue(sender, 32), zeroPadValue(OTHER, 32)],
    data,
  }
}

/** What lookupNonceKey answers for a publish whose parts landed in `hashes`, the Post in the last. */
function sealed(...hashes) {
  return landedOutcome({
    sequence: 1n,
    parts: hashes.map((transactionHash, i) => ({
      part: i + 1,
      sequence: 1n,
      userOp: {
        transactionHash,
        success: true,
        seedUids: i === hashes.length - 1 ? [id('post')] : [],
      },
    })),
  })
}

test('managed accounts are on EntryPoint v0.6', () => {
  assert.equal(MANAGED_ACCOUNT_ENTRY_POINT, '0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789')
})

test("the topic is EntryPoint's UserOperationEvent", () => {
  assert.equal(
    USER_OPERATION_EVENT_TOPIC,
    id('UserOperationEvent(bytes32,address,address,uint256,bool,uint256,uint256)'),
  )
})

test("gas sums actualGasUsed from the sender's UserOperationEvent", async () => {
  const receipts = {
    '0xa': { gasUsed: 900000n, logs: [userOpEvent(OTHER, 5n), userOpEvent(SENDER, 120000n)] },
    '0xb': { gasUsed: 800000n, logs: [userOpEvent(SENDER, 30000n)] },
  }
  const gas = await gasForLanded({
    landed: sealed('0xa', '0xb'),
    readReceipt: async (hash) => receipts[hash],
    entryPoint: ENTRY_POINT,
    sender: SENDER,
  })
  assert.equal(gas, 150000n)
})

test("a receipt without the sender's event from the accounts' EntryPoint throws", async () => {
  for (const logs of [[], [userOpEvent(OTHER, 5n)], [userOpEvent(SENDER, 1n, ENTRY_POINT_V07)]]) {
    await assert.rejects(
      gasForLanded({
        landed: sealed('0xa'),
        readReceipt: async () => ({ gasUsed: 77000n, logs }),
        entryPoint: ENTRY_POINT,
        sender: SENDER,
      }),
      /No UserOperationEvent .* in 0xa/,
    )
  }
})

test('a missing receipt throws rather than counting as no gas', async () => {
  const receipts = { '0xa': { gasUsed: 12n, logs: [userOpEvent(SENDER, 9n)] } }
  await assert.rejects(
    gasForLanded({
      landed: sealed('0xa', '0xb'),
      readReceipt: async (hash) => receipts[hash] ?? null,
      entryPoint: ENTRY_POINT,
      sender: SENDER,
    }),
    /No receipt yet for 0xb/,
  )
})

test("a lookup that isn't sealed answers retry", async () => {
  for (const outcome of ['none', 'partial', 'reverted', 'needs_check']) {
    const answer = await gasUnderKey({
      lookup: async () => ({ outcome }),
      readReceipt: async () => {
        throw new Error('not read')
      },
      entryPoint: ENTRY_POINT,
      sender: SENDER,
    })
    assert.deepEqual(answer, { outcome: 'retry' })
  }
})

test('a sealed lookup answers the gas as a decimal string', async () => {
  const answer = await gasUnderKey({
    lookup: async () => sealed('0xa'),
    readReceipt: async () => ({ gasUsed: 12n, logs: [userOpEvent(SENDER, 9n)] }),
    entryPoint: ENTRY_POINT,
    sender: SENDER,
  })
  assert.deepEqual(answer, { outcome: 'sealed', gasUsed: '9' })
})
