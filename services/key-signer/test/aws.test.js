import { test } from 'node:test'
import assert from 'node:assert/strict'
import { dynamoStore } from '../src/store.js'
import { kmsAdapter, KEY_APP_TAG } from '../src/kms.js'

function recordingClient(answer = () => ({})) {
  const sent = []
  return {
    sent,
    async send(command) {
      sent.push({ name: command.constructor.name, input: command.input })
      return answer(command)
    },
  }
}

test('countAndIncrement adds one to the key-hour counter and returns the new count', async () => {
  const client = recordingClient(() => ({ Attributes: { count: { N: '7' } } }))
  const store = dynamoStore({ client, table: 'signer' })
  assert.equal(await store.countAndIncrement('key-1', '2026-12-18T10'), 7)
  const [{ name, input }] = client.sent
  assert.equal(name, 'UpdateItemCommand')
  assert.equal(input.TableName, 'signer')
  assert.deepEqual(input.Key, { pk: { S: 'rate#key-1#2026-12-18T10' }, sk: { S: 'rate' } })
  assert.match(input.UpdateExpression, /ADD #count :one/)
  // Expires two hours after the hour's start.
  assert.equal(input.ExpressionAttributeValues[':expiresAt'].N, String(Date.parse('2026-12-18T12:00:00Z') / 1000))
})

test('logSignature writes an item under the hour, sorted by time', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 'signer' })
  await store.logSignature({
    keyId: 'key-1',
    message: '0xab',
    length: 32,
    runRef: 'run:1:0',
    callerArn: 'arn:x',
    at: '2026-12-18T10:15:00.000Z',
    signature: '0xsig',
  })
  const [{ name, input }] = client.sent
  assert.equal(name, 'PutItemCommand')
  assert.equal(input.Item.pk.S, 'sig#2026-12-18T10')
  assert.match(input.Item.sk.S, /^2026-12-18T10:15:00.000Z#key-1#/)
  assert.equal(input.Item.length.N, '32')
  assert.equal(input.Item.runRef.S, 'run:1:0')
  assert.equal(input.Item.expiresAt, undefined)
  // Never overwrites an earlier entry.
  assert.match(input.ConditionExpression, /attribute_not_exists/)
})

test('createKey makes a never-exported secp256k1 signing key tagged for the signer', async () => {
  const client = recordingClient(() => ({ KeyMetadata: { KeyId: 'key-1' } }))
  const kms = kmsAdapter({ client, environment: 'staging' })
  assert.deepEqual(await kms.createKey({ grantRef: '0xabc:10', managedAddress: '0xcc' }), { keyId: 'key-1' })
  const [{ name, input }] = client.sent
  assert.equal(name, 'CreateKeyCommand')
  assert.equal(input.KeySpec, 'ECC_SECG_P256K1')
  assert.equal(input.KeyUsage, 'SIGN_VERIFY')
  assert.deepEqual(input.Tags, [
    { TagKey: 'app', TagValue: KEY_APP_TAG },
    { TagKey: 'environment', TagValue: 'staging' },
    { TagKey: 'grantRef', TagValue: '0xabc:10' },
    { TagKey: 'managedAddress', TagValue: '0xcc' },
  ])
})

test('getTags reads a key’s tags as an object', async () => {
  const client = recordingClient(() => ({
    Tags: [
      { TagKey: 'app', TagValue: KEY_APP_TAG },
      { TagKey: 'managedAddress', TagValue: '0xcc' },
    ],
  }))
  const tags = await kmsAdapter({ client }).getTags('key-1')
  assert.deepEqual(tags, { app: KEY_APP_TAG, managedAddress: '0xcc' })
  assert.equal(client.sent[0].name, 'ListResourceTagsCommand')
  assert.equal(client.sent[0].input.KeyId, 'key-1')
})

test('tagManagedAddress sends the managedAddress tag alone', async () => {
  const client = recordingClient()
  await kmsAdapter({ client }).tagManagedAddress('key-1', '0xcc')
  const [{ name, input }] = client.sent
  assert.equal(name, 'TagResourceCommand')
  assert.deepEqual(input, { KeyId: 'key-1', Tags: [{ TagKey: 'managedAddress', TagValue: '0xcc' }] })
})

test('logSignature records the managed account when the key has one', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 'signer' })
  const entry = {
    keyId: 'key-1',
    message: '0xab',
    length: 32,
    runRef: 'r',
    callerArn: 'arn:x',
    at: '2026-12-18T10:15:00.000Z',
    signature: '0xsig',
  }
  await store.logSignature({ ...entry, managedAddress: '0xcc' })
  await store.logSignature({ ...entry, managedAddress: null })
  assert.equal(client.sent[0].input.Item.managedAddress.S, '0xcc')
  assert.equal(client.sent[1].input.Item.managedAddress, undefined)
})

test('sign asks KMS for ECDSA over the digest itself', async () => {
  const client = recordingClient(() => ({ Signature: new Uint8Array([1, 2]) }))
  const kms = kmsAdapter({ client })
  const der = await kms.sign('key-1', `0x${'11'.repeat(32)}`)
  assert.deepEqual([...der], [1, 2])
  const [{ name, input }] = client.sent
  assert.equal(name, 'SignCommand')
  assert.equal(input.MessageType, 'DIGEST')
  assert.equal(input.SigningAlgorithm, 'ECDSA_SHA_256')
  assert.equal(input.Message.length, 32)
})

test('scheduleKeyDeletion waits 30 days', async () => {
  const client = recordingClient()
  await kmsAdapter({ client }).scheduleKeyDeletion('key-1')
  assert.equal(client.sent[0].input.PendingWindowInDays, 30)
})

test('chargeBudgets adds to the key’s and the environment’s hour in one conditional transaction', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 'signer' })
  assert.deepEqual(await store.chargeBudgets('key-1', '2026-12-18T10', 300n, 1000n, 5000n), { ok: true })
  const [{ name, input }] = client.sent
  assert.equal(name, 'TransactWriteItemsCommand')
  const [key, env] = input.TransactItems.map((i) => i.Update)
  assert.deepEqual(key.Key, { pk: { S: 'spend#key#key-1#2026-12-18T10' }, sk: { S: 'spend' } })
  assert.deepEqual(env.Key, { pk: { S: 'spend#env#2026-12-18T10' }, sk: { S: 'spend' } })
  for (const u of [key, env]) {
    assert.equal(u.TableName, 'signer')
    assert.match(u.UpdateExpression, /ADD #wei :wei/)
    assert.match(u.ConditionExpression, /attribute_not_exists\(#wei\) OR #wei <= :room/)
    assert.equal(u.ExpressionAttributeValues[':wei'].N, '300')
    assert.equal(u.ExpressionAttributeValues[':expiresAt'].N, String(Date.parse('2026-12-18T12:00:00Z') / 1000))
  }
  assert.equal(key.ExpressionAttributeValues[':room'].N, '700')
  assert.equal(env.ExpressionAttributeValues[':room'].N, '4700')
})

test('chargeBudgets holds wei past 2^53 exactly', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 'signer' })
  await store.chargeBudgets('k', '2026-12-18T10', 47700000000000123n, 10n ** 30n, 10n ** 36n)
  const key = client.sent[0].input.TransactItems[0].Update
  assert.equal(key.ExpressionAttributeValues[':wei'].N, '47700000000000123')
  assert.equal(key.ExpressionAttributeValues[':room'].N, String(10n ** 30n - 47700000000000123n))
})

test('chargeBudgets names the budget without room when the transaction is cancelled', async () => {
  const cancelled = (codes) => () => {
    const err = new Error('cancelled')
    err.name = 'TransactionCanceledException'
    err.CancellationReasons = codes.map((Code) => ({ Code }))
    throw err
  }
  const store = (codes) => dynamoStore({ client: recordingClient(cancelled(codes)), table: 't' })
  assert.deepEqual(await store(['ConditionalCheckFailed', 'None']).chargeBudgets('k', 'h', 1n, 9n, 9n), { ok: false, over: 'key' })
  assert.deepEqual(await store(['None', 'ConditionalCheckFailed']).chargeBudgets('k', 'h', 1n, 9n, 9n), { ok: false, over: 'env' })
  await assert.rejects(store(['TransactionConflict', 'None']).chargeBudgets('k', 'h', 1n, 9n, 9n), /cancelled/)
})

test('chargeBudgets refuses an amount over either cap without writing', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 't' })
  assert.deepEqual(await store.chargeBudgets('k', '2026-12-18T10', 10n, 9n, 100n), { ok: false, over: 'key' })
  assert.deepEqual(await store.chargeBudgets('k', '2026-12-18T10', 10n, 100n, 9n), { ok: false, over: 'env' })
  assert.equal(client.sent.length, 0)
})

test('logSignature records a UserOp’s decoded fields and a refusal without a signature', async () => {
  const client = recordingClient()
  const store = dynamoStore({ client, table: 'signer' })
  const entry = {
    keyId: 'key-1',
    message: '0xab',
    length: 32,
    runRef: 'anchor:1:1',
    callerArn: 'arn:x',
    at: '2026-12-18T10:15:00.000Z',
    userOp: { sender: '0xcc', nonceKeyPart: 'unchecked', paymaster: null, mostCost: '123' },
  }
  await store.logSignature({ ...entry, signature: '0xsig', wouldRefuse: 'policy_gas' })
  await store.logSignature({ ...entry, refused: 'policy_call' })
  const [signed, refused] = client.sent.map((c) => c.input.Item)
  assert.deepEqual(signed.userOp, { M: { sender: { S: '0xcc' }, nonceKeyPart: { S: 'unchecked' }, mostCost: { S: '123' } } })
  assert.equal(signed.wouldRefuse.S, 'policy_gas')
  assert.equal(signed.refused, undefined)
  assert.equal(refused.signature, undefined)
  assert.equal(refused.refused.S, 'policy_call')
})
