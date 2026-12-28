import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createPublicClient, custom } from 'viem'

// A bundler can put several accounts' publishes in one transaction, so Seed waits for the same hash
// once per publish, on one viem client. viem shares one wait between them, and before 2.58.0 a third
// that arrived after the first two were answered was never answered: it timed out after 180 s and
// its publish was reported failed, though it had landed.
test('three publishes in one transaction each get its receipt', async () => {
  const hash = `0x${'ab'.repeat(32)}`
  const client = createPublicClient({
    transport: custom({
      request: async ({ method }) =>
        method === 'eth_getTransactionReceipt'
          ? { transactionHash: hash, blockNumber: '0x1', status: '0x1', logs: [], type: '0x2' }
          : '0x1',
    }),
  })
  const wait = () => client.waitForTransactionReceipt({ hash, timeout: 1000 })
  await Promise.all([wait(), wait()])
  assert.equal((await wait()).transactionHash, hash)
})
