import { test } from 'node:test'
import assert from 'node:assert/strict'
import { getUserOperationHash } from 'viem/account-abstraction'
import { decodeExecute, mostCost, nonceKeyOf, parseUserOp, paymasterOf, userOpHash } from '../src/userOp.js'
import { publishNonceKey } from '../src/nonceKey.js'
import { CHAIN_ID, ENTRY_POINT, EXECUTOR, MULTI_PUBLISH, PAYMASTER, executeBatchCallData, userOpFor } from './userOps.js'

const SENDER = '0x93aB750a8a227ac3E69A52899d5DD9E047c21433'

test('the hash is EntryPoint v0.6’s getUserOpHash', () => {
  const raw = userOpFor(SENDER)
  const op = parseUserOp(raw)
  const expected = getUserOperationHash({
    chainId: Number(CHAIN_ID),
    entryPointAddress: ENTRY_POINT,
    entryPointVersion: '0.6',
    userOperation: {
      sender: raw.sender,
      nonce: BigInt(raw.nonce),
      initCode: raw.initCode,
      callData: raw.callData,
      callGasLimit: BigInt(raw.callGasLimit),
      verificationGasLimit: BigInt(raw.verificationGasLimit),
      preVerificationGas: BigInt(raw.preVerificationGas),
      maxFeePerGas: BigInt(raw.maxFeePerGas),
      maxPriorityFeePerGas: BigInt(raw.maxPriorityFeePerGas),
      paymasterAndData: raw.paymasterAndData,
      signature: '0x',
    },
  })
  assert.equal(userOpHash(op, { entryPoint: ENTRY_POINT, chainId: BigInt(CHAIN_ID) }), expected)
  // The chain id and EntryPoint are part of it.
  assert.notEqual(userOpHash(op, { entryPoint: ENTRY_POINT, chainId: 10n }), expected)
})

test('integers are decimal strings; anything else is refused by field', () => {
  for (const [field, value] of [
    ['nonce', '0x10'],
    ['callGasLimit', -1],
    ['maxFeePerGas', '1.5'],
    ['preVerificationGas', undefined],
    ['verificationGasLimit', `1${'0'.repeat(78)}`],
  ]) {
    assert.throws(() => parseUserOp(userOpFor(SENDER, { [field]: value })), { message: `invalid_user_op_${field}` })
  }
  assert.equal(parseUserOp(userOpFor(SENDER, { callGasLimit: 5 })).callGasLimit, 5n)
})

test('bytes are 0x hex, and the sender an address', () => {
  assert.throws(() => parseUserOp(userOpFor(SENDER, { initCode: '' })), { message: 'invalid_user_op_initCode' })
  assert.throws(() => parseUserOp(userOpFor(SENDER, { callData: '0xabc' })), { message: 'invalid_user_op_callData' })
  assert.throws(() => parseUserOp(userOpFor('0x1234')), { message: 'invalid_user_op_sender' })
  assert.throws(() => parseUserOp([]), { message: 'invalid_user_op_object' })
})

test('execute decodes to its target, value and the inner selector; executeBatch does not', () => {
  const op = parseUserOp(userOpFor(SENDER))
  assert.deepEqual(decodeExecute(op.callData), { target: EXECUTOR.toLowerCase(), value: 0n, selector: MULTI_PUBLISH })
  assert.equal(decodeExecute(executeBatchCallData()), null)
  assert.equal(decodeExecute('0x'), null)
  assert.equal(decodeExecute('0xb61d27f6'), null)
})

test('the nonce key is the nonce’s upper 192 bits', () => {
  const op = parseUserOp(userOpFor(SENDER, { runRef: 'run:7:2', part: 3, sequence: 5n }))
  assert.equal(nonceKeyOf(op), publishNonceKey('run:7:2', 3))
})

test('the most it can cost counts verification gas three times when a paymaster pays', () => {
  const sponsored = parseUserOp(userOpFor(SENDER))
  assert.equal(paymasterOf(sponsored), PAYMASTER)
  assert.equal(mostCost(sponsored), (4293023n + 119359n * 3n + 128942n) * 1000300n)
  const unsponsored = parseUserOp(userOpFor(SENDER, { paymasterAndData: '0x' }))
  assert.equal(paymasterOf(unsponsored), null)
  assert.equal(mostCost(unsponsored), (4293023n + 119359n + 128942n) * 1000300n)
})
