// The policy a UserOp must meet before the signer signs it (permapress 0319). Every value comes
// from the stack's parameters, none from the request. Each rule answers its `policy_<rule>` or
// null; the budget rule is the handler's, since it writes to the store.
import { decodeExecute, mostCost, nonceKeyOf, paymasterOf } from './userOp.js'
import { publishNonceKey } from './nonceKey.js'

export const POLICY_MODES = new Set(['report', 'enforce'])
// An anchor's runRef. Seed's anchorArchive takes no nonce key yet, so an anchor goes out under a
// random one and the nonce key rule can't hold it to its run (0319, Rollout).
export const ANCHOR_RUN_REF_PREFIX = 'anchor:'

const ADDRESS = /^0x[0-9a-fA-F]{40}$/
const SELECTOR = /^0x[0-9a-fA-F]{8}$/

function list(value) {
  return (value ?? '')
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean)
}

function wholeNumber(env, name) {
  const text = env[name]?.trim()
  if (!text || !/^\d+$/.test(text)) throw new Error(`${name} must be a whole number`)
  return BigInt(text)
}

/**
 * The policy from the Lambda's environment, or throws naming the first bad value. Unset
 * POLICY_MODE means the stack predates the policy: null, and /sign takes no UserOp.
 */
export function policyConfig(env) {
  const mode = env.POLICY_MODE?.trim()
  if (!mode) return null
  if (!POLICY_MODES.has(mode)) throw new Error('POLICY_MODE must be report or enforce')
  const entryPoint = env.ENTRY_POINT?.trim() ?? ''
  const executor = env.EXECUTOR?.trim() ?? ''
  if (!ADDRESS.test(entryPoint)) throw new Error('ENTRY_POINT must be an address')
  if (!ADDRESS.test(executor)) throw new Error('EXECUTOR must be an address')
  const selectors = list(env.EXECUTOR_SELECTORS)
  if (selectors.length === 0 || !selectors.every((s) => SELECTOR.test(s))) {
    throw new Error('EXECUTOR_SELECTORS must list 4-byte selectors')
  }
  const paymasters = list(env.PAYMASTERS)
  if (!paymasters.every((p) => ADDRESS.test(p))) throw new Error('PAYMASTERS must list addresses')
  const maxParts = Number(wholeNumber(env, 'MAX_PARTS'))
  if (maxParts < 1 || maxParts > 1000) throw new Error('MAX_PARTS must be 1 to 1000')
  return {
    mode,
    chainId: wholeNumber(env, 'CHAIN_ID'),
    entryPoint: entryPoint.toLowerCase(),
    executor: executor.toLowerCase(),
    selectors: new Set(selectors),
    paymasters: new Set(paymasters),
    maxPreVerificationGas: wholeNumber(env, 'MAX_PRE_VERIFICATION_GAS'),
    maxFeePerGas: wholeNumber(env, 'MAX_FEE_PER_GAS'),
    maxPriorityFeePerGas: wholeNumber(env, 'MAX_PRIORITY_FEE_PER_GAS'),
    maxUserOpCost: wholeNumber(env, 'MAX_USER_OP_COST'),
    keySpendPerHour: wholeNumber(env, 'KEY_SPEND_PER_HOUR'),
    envSpendPerHour: wholeNumber(env, 'ENV_SPEND_PER_HOUR'),
    maxParts,
  }
}

/** The part 1..maxParts whose publishNonceKey(runRef, part) is `key`, or null. */
export function matchNonceKeyPart(key, runRef, maxParts) {
  for (let part = 1; part <= maxParts; part++) {
    if (publishNonceKey(runRef, part) === key) return part
  }
  return null
}

/**
 * Every rule but the budget, in 0319's order. `fields` is what the log records of the UserOp;
 * `failed` lists each rule it breaks, first first.
 */
export function checkUserOp(op, { managedAddress, runRef, config }) {
  const call = decodeExecute(op.callData)
  const paymaster = paymasterOf(op)
  const cost = mostCost(op)
  const nonceKey = nonceKeyOf(op)
  const anchor = runRef.startsWith(ANCHOR_RUN_REF_PREFIX)
  const part = anchor ? null : matchNonceKeyPart(nonceKey, runRef, config.maxParts)
  const failed = []
  // A key without a managedAddress tag can't be held to an account, so it fails this rule.
  if (!managedAddress || op.sender !== managedAddress) failed.push('policy_sender')
  if (op.initCode !== '0x') failed.push('policy_init_code')
  if (
    !call ||
    call.target !== config.executor ||
    call.value !== 0n ||
    !call.selector ||
    !config.selectors.has(call.selector)
  ) {
    failed.push('policy_call')
  }
  if (!anchor && part === null) failed.push('policy_nonce_key')
  if (paymaster ? !config.paymasters.has(paymaster) : config.paymasters.size > 0) {
    failed.push('policy_paymaster')
  }
  if (
    op.preVerificationGas > config.maxPreVerificationGas ||
    op.maxFeePerGas > config.maxFeePerGas ||
    op.maxPriorityFeePerGas > config.maxPriorityFeePerGas ||
    cost > config.maxUserOpCost
  ) {
    failed.push('policy_gas')
  }
  const fields = {
    sender: op.sender,
    target: call?.target ?? null,
    selector: call?.selector ?? null,
    nonceKey: `0x${nonceKey.toString(16)}`,
    nonceKeyPart: anchor ? 'unchecked' : part,
    paymaster,
    callGasLimit: op.callGasLimit.toString(),
    verificationGasLimit: op.verificationGasLimit.toString(),
    preVerificationGas: op.preVerificationGas.toString(),
    maxFeePerGas: op.maxFeePerGas.toString(),
    maxPriorityFeePerGas: op.maxPriorityFeePerGas.toString(),
    mostCost: cost.toString(),
  }
  return { failed, fields, cost }
}
