import { test } from 'node:test'
import assert from 'node:assert/strict'
import { checkUserOp, policyConfig } from '../src/policy.js'
import { parseUserOp } from '../src/userOp.js'
import { EXECUTOR, executeBatchCallData, executeCallData, PAYMASTER, policyEnv, userOpFor } from './userOps.js'

const MANAGED = '0x93ab750a8a227ac3e69a52899d5dd9e047c21433'
const config = policyConfig(policyEnv())

function check(fields = {}, { runRef = 'run:46:1', managedAddress = MANAGED, env } = {}) {
  const { runRef: opRunRef = runRef, ...rest } = fields
  const op = parseUserOp(userOpFor(MANAGED, { runRef: opRunRef, ...rest }))
  return checkUserOp(op, { managedAddress, runRef, config: env ? policyConfig(policyEnv(env)) : config })
}

test('a publish shaped like the nine on chain passes every rule', () => {
  const { failed, fields, cost } = check()
  assert.deepEqual(failed, [])
  assert.equal(fields.sender, MANAGED)
  assert.equal(fields.target, EXECUTOR.toLowerCase())
  assert.equal(fields.selector, '0xa1263421')
  assert.equal(fields.nonceKeyPart, 1)
  assert.equal(fields.paymaster, PAYMASTER)
  assert.equal(fields.mostCost, cost.toString())
})

test('policy_sender: another account, or a key with no managed account', () => {
  assert.deepEqual(check({ sender: '0x00000000000000000000000000000000000000aa' }).failed, ['policy_sender'])
  assert.deepEqual(check({}, { managedAddress: null }).failed, ['policy_sender'])
})

test('policy_init_code: the account must exist already', () => {
  assert.deepEqual(check({ initCode: '0xabcd' }).failed, ['policy_init_code'])
})

test('policy_call: only execute(executor, 0, a listed function)', () => {
  const other = '0x00000000000000000000000000000000000000bb'
  assert.deepEqual(check({ callData: executeCallData({ target: other }) }).failed, ['policy_call'])
  assert.deepEqual(check({ callData: executeCallData({ value: 1n }) }).failed, ['policy_call'])
  assert.deepEqual(check({ callData: executeCallData({ data: '0xdeadbeef' }) }).failed, ['policy_call'])
  assert.deepEqual(check({ callData: executeCallData({ data: '0x' }) }).failed, ['policy_call'])
  assert.deepEqual(check({ callData: executeBatchCallData() }).failed, ['policy_call'])
  assert.deepEqual(check({ callData: '0x12345678' }).failed, ['policy_call'])
})

test('policy_nonce_key: the run’s key for a part up to MaxParts', () => {
  assert.deepEqual(check({ part: 8 }).failed, [])
  assert.equal(check({ part: 8 }).fields.nonceKeyPart, 8)
  assert.deepEqual(check({ part: 9 }).failed, ['policy_nonce_key'])
  assert.deepEqual(check({ runRef: 'run:47:1' }).failed, ['policy_nonce_key'])
  assert.deepEqual(check({ part: 9 }, { env: { MAX_PARTS: '9' } }).failed, [])
})

test('an anchor’s runRef skips the nonce key rule and logs it unchecked', () => {
  const anchor = check({ runRef: 'whatever' }, { runRef: 'anchor:12:1' })
  assert.deepEqual(anchor.failed, [])
  assert.equal(anchor.fields.nonceKeyPart, 'unchecked')
  // Every other rule still holds an anchor.
  assert.deepEqual(check({ initCode: '0x01' }, { runRef: 'anchor:12:1' }).failed, ['policy_init_code'])
})

test('policy_paymaster: one of the list, or none where none is accepted', () => {
  const other = `0x${'cd'.repeat(20)}${'ab'.repeat(97)}`
  assert.deepEqual(check({ paymasterAndData: other }).failed, ['policy_paymaster'])
  assert.deepEqual(check({ paymasterAndData: '0x' }).failed, ['policy_paymaster'])
  assert.deepEqual(check({ paymasterAndData: '0x' }, { env: { PAYMASTERS: '' } }).failed, [])
  assert.deepEqual(check({}, { env: { PAYMASTERS: '' } }).failed, ['policy_paymaster'])
  // A list: the old and the new paymaster both pass.
  const two = { PAYMASTERS: `0x${'cd'.repeat(20)}, ${PAYMASTER.toUpperCase().replace('0X', '0x')}` }
  assert.deepEqual(check({ paymasterAndData: other }, { env: two }).failed, [])
  assert.deepEqual(check({}, { env: two }).failed, [])
})

test('policy_gas: each fee field and the most it can cost have their own cap', () => {
  assert.deepEqual(check({ preVerificationGas: '1289421' }).failed, ['policy_gas'])
  assert.deepEqual(check({ maxFeePerGas: '10003001' }).failed, ['policy_gas'])
  assert.deepEqual(check({ maxPriorityFeePerGas: '10000001' }).failed, ['policy_gas'])
  assert.deepEqual(check({ callGasLimit: '50000000' }).failed, ['policy_gas'])
  assert.deepEqual(check({ preVerificationGas: '1289420' }).failed, [])
})

test('every broken rule is listed, in 0319’s order', () => {
  const { failed } = check({ sender: '0x00000000000000000000000000000000000000aa', initCode: '0x01', maxFeePerGas: '99999999999' })
  assert.deepEqual(failed, ['policy_sender', 'policy_init_code', 'policy_gas'])
})

test('the configuration refuses a bad parameter and is off without POLICY_MODE', () => {
  assert.equal(policyConfig({}), null)
  assert.throws(() => policyConfig(policyEnv({ POLICY_MODE: 'audit' })), /POLICY_MODE/)
  assert.throws(() => policyConfig(policyEnv({ EXECUTOR: '0x12' })), /EXECUTOR/)
  assert.throws(() => policyConfig(policyEnv({ EXECUTOR_SELECTORS: '' })), /EXECUTOR_SELECTORS/)
  assert.throws(() => policyConfig(policyEnv({ PAYMASTERS: 'nope' })), /PAYMASTERS/)
  assert.throws(() => policyConfig(policyEnv({ MAX_FEE_PER_GAS: '1e9' })), /MAX_FEE_PER_GAS/)
  assert.throws(() => policyConfig(policyEnv({ MAX_PARTS: '0' })), /MAX_PARTS/)
})
