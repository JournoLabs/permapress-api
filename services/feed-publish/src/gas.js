/**
 * The gas one Re-publish post cost, for the staff report (migration_report): read from the
 * receipts of what landed under the run's nonce key. A transaction the bundler sent carries other
 * accounts' UserOps too, so each receipt counts only the EntryPoint `UserOperationEvent` whose
 * sender is the run's ManagedAccount; a receipt without one counts its whole `gasUsed`.
 */
import { AbiCoder, getAddress, id } from 'ethers'

export const USER_OPERATION_EVENT_TOPIC = id(
  'UserOperationEvent(bytes32,address,address,uint256,bool,uint256,uint256)',
)

function topicAddress(topic) {
  return getAddress(`0x${topic.slice(-40)}`)
}

function sendersGas(receipt, entryPoint, sender) {
  const ep = getAddress(entryPoint)
  const who = getAddress(sender)
  let found = false
  let gas = 0n
  for (const log of receipt?.logs ?? []) {
    if (!log?.address || getAddress(log.address) !== ep) continue
    if (log.topics?.[0] !== USER_OPERATION_EVENT_TOPIC || !log.topics[2]) continue
    if (topicAddress(log.topics[2]) !== who) continue
    const [, , , actualGasUsed] = AbiCoder.defaultAbiCoder().decode(
      ['uint256', 'bool', 'uint256', 'uint256'],
      log.data,
    )
    gas += actualGasUsed
    found = true
  }
  return found ? gas : BigInt(receipt?.gasUsed ?? 0)
}

/** Summed over every transaction that landed under the key (each part of a split publish). */
export async function gasForLanded({ landed, readReceipt, entryPoint, sender }) {
  const hashes = Array.isArray(landed?.transactionHashes) && landed.transactionHashes.length
    ? landed.transactionHashes
    : [landed?.transactionHash].filter(Boolean)
  let total = 0n
  for (const hash of hashes) {
    total += sendersGas(await readReceipt(hash), entryPoint, sender)
  }
  return total
}

/** `{ outcome: 'sealed', gasUsed }` (a decimal string), or `{ outcome: 'retry' }` for any other lookup. */
export async function gasUnderKey({ lookup, readReceipt, entryPoint, sender }) {
  const landed = await lookup()
  if (landed?.outcome !== 'sealed') return { outcome: 'retry' }
  const gas = await gasForLanded({ landed, readReceipt, entryPoint, sender })
  return { outcome: 'sealed', gasUsed: gas.toString() }
}
