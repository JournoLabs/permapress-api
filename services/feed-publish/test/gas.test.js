import { test } from 'node:test'
import assert from 'node:assert/strict'
import { AbiCoder, id, zeroPadValue } from 'ethers'
import { gasForLanded, gasUnderKey, USER_OPERATION_EVENT_TOPIC } from '../src/gas.js'

const ENTRY_POINT = '0x0000000071727De22E5E9d8BAf0edAc6f37da032'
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
    landed: { outcome: 'sealed', transactionHashes: ['0xa', '0xb'] },
    readReceipt: async (hash) => receipts[hash],
    entryPoint: ENTRY_POINT,
    sender: SENDER,
  })
  assert.equal(gas, 150000n)
})

test('a receipt without the event falls back to gasUsed', async () => {
  const gas = await gasForLanded({
    landed: { outcome: 'sealed', transactionHash: '0xa' },
    readReceipt: async () => ({
      gasUsed: 77000n,
      logs: [userOpEvent(SENDER, 1n, '0x3333333333333333333333333333333333333333')],
    }),
    entryPoint: ENTRY_POINT,
    sender: SENDER,
  })
  assert.equal(gas, 77000n)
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
    lookup: async () => ({ outcome: 'sealed', transactionHash: '0xa' }),
    readReceipt: async () => ({ gasUsed: 12n, logs: [userOpEvent(SENDER, 9n)] }),
    entryPoint: ENTRY_POINT,
    sender: SENDER,
  })
  assert.deepEqual(answer, { outcome: 'sealed', gasUsed: '9' })
})
