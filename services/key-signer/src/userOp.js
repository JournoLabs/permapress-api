// EntryPoint v0.6 UserOps, the version thirdweb's managed account factory uses (permapress 0319).
//
// A UserOp arrives as thirdweb's `originalMessage` serializes it: integers as decimal strings,
// bytes as 0x hex. Everything here is computed from the UserOp itself; nothing the caller says
// about it is trusted.
import { decodeFunctionData, encodeAbiParameters, keccak256 } from 'viem'

const INTEGER_FIELDS = [
  'nonce',
  'callGasLimit',
  'verificationGasLimit',
  'preVerificationGas',
  'maxFeePerGas',
  'maxPriorityFeePerGas',
]
const BYTES_FIELDS = ['initCode', 'callData', 'paymasterAndData']
const UINT256_MAX = (1n << 256n) - 1n
// A function URL takes at most 6 MB; a publish's callData has been under 6 KB.
const MAX_BYTES_LENGTH = 512 * 1024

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
    stateMutability: 'nonpayable',
  },
]

export class UserOpInvalid extends Error {
  constructor(field) {
    super(`invalid_user_op_${field}`)
    this.name = 'UserOpInvalid'
    this.field = field
  }
}

function integer(value, field) {
  // Decimal strings, as thirdweb's stringify writes bigints; a safe-integer number is accepted too.
  const text = typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : value
  if (typeof text !== 'string' || !/^\d{1,78}$/.test(text)) throw new UserOpInvalid(field)
  const n = BigInt(text)
  if (n > UINT256_MAX) throw new UserOpInvalid(field)
  return n
}

function bytes(value, field) {
  if (typeof value !== 'string' || !/^0x([0-9a-fA-F]{2})*$/.test(value)) throw new UserOpInvalid(field)
  if ((value.length - 2) / 2 > MAX_BYTES_LENGTH) throw new UserOpInvalid(field)
  return value.toLowerCase()
}

/** The v0.6 UserOp from a request body's `userOp`, integers as bigints and hex lowercased. */
export function parseUserOp(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new UserOpInvalid('object')
  const sender = value.sender
  if (typeof sender !== 'string' || !/^0x[0-9a-fA-F]{40}$/.test(sender)) throw new UserOpInvalid('sender')
  const op = { sender: sender.toLowerCase() }
  for (const field of INTEGER_FIELDS) op[field] = integer(value[field], field)
  for (const field of BYTES_FIELDS) op[field] = bytes(value[field], field)
  return op
}

/** EntryPoint v0.6's getUserOpHash: the hash a session key personal_signs. */
export function userOpHash(op, { entryPoint, chainId }) {
  const packed = encodeAbiParameters(
    [
      { type: 'address' },
      { type: 'uint256' },
      { type: 'bytes32' },
      { type: 'bytes32' },
      { type: 'uint256' },
      { type: 'uint256' },
      { type: 'uint256' },
      { type: 'uint256' },
      { type: 'uint256' },
      { type: 'bytes32' },
    ],
    [
      op.sender,
      op.nonce,
      keccak256(op.initCode),
      keccak256(op.callData),
      op.callGasLimit,
      op.verificationGasLimit,
      op.preVerificationGas,
      op.maxFeePerGas,
      op.maxPriorityFeePerGas,
      keccak256(op.paymasterAndData),
    ],
  )
  return keccak256(
    encodeAbiParameters(
      [{ type: 'bytes32' }, { type: 'address' }, { type: 'uint256' }],
      [keccak256(packed), entryPoint, BigInt(chainId)],
    ),
  )
}

/**
 * The account's `execute(target, value, data)` from callData, with the inner call's selector, or
 * null for any other call (`executeBatch` included) or callData that doesn't decode.
 */
export function decodeExecute(callData) {
  try {
    const { functionName, args } = decodeFunctionData({ abi: EXECUTE_ABI, data: callData })
    if (functionName !== 'execute') return null
    const [target, value, data] = args
    return {
      target: target.toLowerCase(),
      value,
      selector: data.length >= 10 ? data.slice(0, 10).toLowerCase() : null,
    }
  } catch {
    return null
  }
}

/** The 192-bit nonce key: the nonce's upper bits, above the 64-bit sequence. */
export function nonceKeyOf(op) {
  return op.nonce >> 64n
}

/** The paymaster: the first 20 bytes of paymasterAndData, or null when it is empty. */
export function paymasterOf(op) {
  return op.paymasterAndData.length >= 42 ? op.paymasterAndData.slice(0, 42) : null
}

/**
 * The most the UserOp can cost: EntryPoint v0.6's prefund. A paymaster's postOp can use the
 * verification gas twice more, so it counts three times when one pays.
 */
export function mostCost(op) {
  const verification = op.verificationGasLimit * (paymasterOf(op) ? 3n : 1n)
  return (op.callGasLimit + verification + op.preVerificationGas) * op.maxFeePerGas
}
