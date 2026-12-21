/**
 * EntryPoint v0.6's UserOp hash, from the UserOp's fields alone. thirdweb's smart wallet hands the
 * session key's signMessage the hash as `message.raw` and the UserOp as `originalMessage`
 * (thirdweb's stringify: bigints as decimal strings). src/remoteSigner.js recomputes the hash
 * here and sends the key signer the UserOp only when the two agree (permapress 0319).
 */
import { ethers } from 'ethers'

const coder = ethers.AbiCoder.defaultAbiCoder()

export const USER_OP_FIELDS = [
  'sender',
  'nonce',
  'initCode',
  'callData',
  'callGasLimit',
  'verificationGasLimit',
  'preVerificationGas',
  'maxFeePerGas',
  'maxPriorityFeePerGas',
  'paymasterAndData',
]
const INTEGER_FIELDS = new Set([
  'nonce',
  'callGasLimit',
  'verificationGasLimit',
  'preVerificationGas',
  'maxFeePerGas',
  'maxPriorityFeePerGas',
])

/**
 * The fields EntryPoint v0.6 hashes, from thirdweb's `originalMessage` (a JSON string or an
 * object): integers as decimal strings, bytes as lowercase hex. Throws on anything else, a
 * v0.7 UserOp (no initCode or paymasterAndData) included.
 */
export function userOpFromOriginalMessage(originalMessage) {
  const parsed = typeof originalMessage === 'string' ? JSON.parse(originalMessage) : originalMessage
  if (!parsed || typeof parsed !== 'object') throw new Error('originalMessage is not a UserOp')
  const op = {}
  for (const field of USER_OP_FIELDS) {
    const value = parsed[field]
    if (field === 'sender') {
      if (typeof value !== 'string' || !ethers.isAddress(value)) throw new Error('UserOp has no sender')
      op.sender = value
    } else if (INTEGER_FIELDS.has(field)) {
      if (typeof value !== 'string' && typeof value !== 'number' && typeof value !== 'bigint') {
        throw new Error(`UserOp has no ${field}`)
      }
      op[field] = BigInt(value).toString()
    } else {
      if (typeof value !== 'string' || !ethers.isHexString(value)) throw new Error(`UserOp has no ${field}`)
      op[field] = value.toLowerCase()
    }
  }
  return op
}

/** EntryPoint v0.6's getUserOpHash for `op` on `entryPoint` and `chainId`. */
export function userOpHashV06(op, entryPoint, chainId) {
  const packed = coder.encode(
    ['address', 'uint256', 'bytes32', 'bytes32', 'uint256', 'uint256', 'uint256', 'uint256', 'uint256', 'bytes32'],
    [
      op.sender,
      BigInt(op.nonce),
      ethers.keccak256(op.initCode),
      ethers.keccak256(op.callData),
      BigInt(op.callGasLimit),
      BigInt(op.verificationGasLimit),
      BigInt(op.preVerificationGas),
      BigInt(op.maxFeePerGas),
      BigInt(op.maxPriorityFeePerGas),
      ethers.keccak256(op.paymasterAndData),
    ],
  )
  return ethers.keccak256(
    coder.encode(['bytes32', 'address', 'uint256'], [ethers.keccak256(packed), entryPoint, BigInt(chainId)]),
  )
}
