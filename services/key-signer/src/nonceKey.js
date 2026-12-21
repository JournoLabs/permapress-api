// Seed's publishNonceKey, vendored from @seedprotocol/publish (helpers/pinnedNonce). A publish
// under host key `key` sends part 1 under publishNonceKey(key) and part k under
// publishNonceKey(key, k) (Seed ADR 0036). test/nonceKey.test.js pins this to Seed's export at
// feed-publish's version: when Seed changes it, this changes in the same release.
import { keccak256, stringToBytes } from 'viem'

export function publishNonceKey(key, part = 1) {
  const text = part === 1 ? `seed-publish-nonce-key:${key}` : `seed-publish-nonce-key:${key}:part:${part}`
  return BigInt(keccak256(stringToBytes(text))) >> 64n
}
