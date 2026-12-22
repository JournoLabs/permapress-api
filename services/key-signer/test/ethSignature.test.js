import { test } from 'node:test'
import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { privateKeyToAccount, generatePrivateKey } from 'viem/accounts'
import {
  derToEthSignature,
  personalDigest,
  spkiToAddress,
  SignatureMismatch,
} from '../src/ethSignature.js'
import { kmsLikeSign, publicPoint, spkiOf } from './helpers.js'

const privateKey = generatePrivateKey()
const account = privateKeyToAccount(privateKey)

for (const length of [32, 48]) {
  test(`a ${length}-byte message signs as personal_sign from either DER half`, async () => {
    const raw = new Uint8Array(randomBytes(length))
    const expected = await account.signMessage({ message: { raw } })
    const digest = personalDigest(raw)
    const { low, high } = kmsLikeSign(privateKey, digest)
    assert.equal(await derToEthSignature(low, digest, account.address), expected)
    assert.equal(await derToEthSignature(high, digest, account.address), expected)
  })
}

test('spkiToAddress reads the address from a KMS public key', () => {
  assert.equal(spkiToAddress(spkiOf(publicPoint(privateKey))), account.address)
})

test('derToEthSignature refuses a signature that recovers to neither v', async () => {
  const raw = new Uint8Array(randomBytes(32))
  const digest = personalDigest(raw)
  const { low } = kmsLikeSign(generatePrivateKey(), digest)
  await assert.rejects(derToEthSignature(low, digest, account.address), SignatureMismatch)
})
