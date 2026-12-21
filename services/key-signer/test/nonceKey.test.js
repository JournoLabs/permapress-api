// Pins the vendored publishNonceKey to Seed's export, at the version feed-publish depends on.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { publishNonceKey } from '../src/nonceKey.js'

const here = new URL('.', import.meta.url)
const own = JSON.parse(readFileSync(new URL('../package.json', here)))
const feedPublish = JSON.parse(readFileSync(new URL('../../feed-publish/package.json', here)))

test('the dev dependency is the @seedprotocol/publish feed-publish uses', () => {
  assert.equal(own.devDependencies['@seedprotocol/publish'], feedPublish.dependencies['@seedprotocol/publish'])
})

test('publishNonceKey matches Seed’s for every part', async () => {
  // Seed's EAS dependency needs this before it loads under Node (feed-publish's test script
  // imports it the same way).
  await import('@seedprotocol/sdk/node-eas-lodash')
  const seed = await import('@seedprotocol/publish')
  for (const key of ['run:46:1', 'run:51:3', 'anchor:12:1', 'é ünïcode']) {
    for (const part of [1, 2, 8, 100]) {
      assert.equal(publishNonceKey(key, part), seed.publishNonceKey(key, part), `${key} part ${part}`)
    }
    assert.equal(publishNonceKey(key), seed.publishNonceKey(key))
  }
})
