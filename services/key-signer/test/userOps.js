// Test-only UserOps shaped like the ones session keys signed on OP Sepolia (permapress 0319):
// execute(executor, 0, multiPublish(…)) under a run's nonce key, with a paymaster.
import { encodeFunctionData } from 'viem'
import { publishNonceKey } from '../src/nonceKey.js'

export const CHAIN_ID = '11155420'
export const ENTRY_POINT = '0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789'
export const EXECUTOR = '0xa4799d6D6AF110D5d69437488aBC31A5ef8ACA5f'
export const MULTI_PUBLISH = '0xa1263421'
export const PAYMASTER = '0x6442f4729ee8c890d310ef92845d43184a12ee6a'

const EXECUTE_ABI = [
  {
    type: 'function',
    name: 'execute',
    inputs: [
      { name: 'target', type: 'address' },
      { name: 'value', type: 'uint256' },
      { name: 'data', type: 'bytes' },
    ],
    outputs: [],
  },
  {
    type: 'function',
    name: 'executeBatch',
    inputs: [
      { name: 'target', type: 'address[]' },
      { name: 'value', type: 'uint256[]' },
      { name: 'data', type: 'bytes[]' },
    ],
    outputs: [],
  },
]

export function executeCallData({ target = EXECUTOR, value = 0n, data = `${MULTI_PUBLISH}${'00'.repeat(64)}` } = {}) {
  return encodeFunctionData({ abi: EXECUTE_ABI, functionName: 'execute', args: [target, value, data] })
}

export function executeBatchCallData() {
  return encodeFunctionData({
    abi: EXECUTE_ABI,
    functionName: 'executeBatch',
    args: [[EXECUTOR], [0n], [`${MULTI_PUBLISH}${'00'.repeat(64)}`]],
  })
}

/** The policy stack parameters as the Lambda's env, at staging's starting values. */
export function policyEnv(overrides = {}) {
  return {
    POLICY_MODE: 'enforce',
    CHAIN_ID,
    ENTRY_POINT,
    EXECUTOR,
    EXECUTOR_SELECTORS: MULTI_PUBLISH,
    PAYMASTERS: PAYMASTER,
    MAX_PRE_VERIFICATION_GAS: '1289420',
    MAX_FEE_PER_GAS: '10003000',
    MAX_PRIORITY_FEE_PER_GAS: '10000000',
    MAX_USER_OP_COST: '47700000000000',
    KEY_SPEND_PER_HOUR: '30000000000000000',
    ENV_SPEND_PER_HOUR: '1000000000000000000',
    MAX_PARTS: '8',
    ...overrides,
  }
}

/** A UserOp as thirdweb's originalMessage serializes it, for `sender` under run key `runRef`. */
export function userOpFor(sender, { runRef = 'run:46:1', part = 1, sequence = 0n, ...fields } = {}) {
  const nonce = (publishNonceKey(runRef, part) << 64n) | sequence
  return {
    sender,
    nonce: nonce.toString(),
    initCode: '0x',
    callData: executeCallData(),
    callGasLimit: '4293023',
    verificationGasLimit: '119359',
    preVerificationGas: '128942',
    maxFeePerGas: '1000300',
    maxPriorityFeePerGas: '1000000',
    paymasterAndData: `${PAYMASTER}${'ab'.repeat(97)}`,
    signature: '0x',
    ...fields,
  }
}
