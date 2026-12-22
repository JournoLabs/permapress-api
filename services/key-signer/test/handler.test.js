import { test } from 'node:test'
import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { bytesToHex, hashMessage, hexToBytes, recoverAddress } from 'viem'
import { makeHandler, POLICY_REFUSAL_MARKER } from '../src/handler.js'
import { mostCost, parseUserOp, userOpHash } from '../src/userOp.js'
import { fakeKms, memoryStore } from './fakes.js'
import { CHAIN_ID, ENTRY_POINT, PAYMASTER, policyEnv, userOpFor } from './userOps.js'

const CREATE = 'arn:aws:iam::111111111111:user/key-signer-create'
const SIGN = 'arn:aws:iam::111111111111:user/key-signer-sign'
const MANAGED = '0x00000000000000000000000000000000000000Cc'
const OTHER_MANAGED = '0x00000000000000000000000000000000000000dd'

function setup(env = {}) {
  const kms = fakeKms({ environment: env.ENVIRONMENT })
  const store = memoryStore()
  const handler = makeHandler({
    kms,
    store,
    env: { CREATE_CALLER_ARNS: CREATE, SIGN_CALLER_ARNS: SIGN, ...env },
    now: () => new Date('2026-12-18T10:15:00Z'),
  })
  const call = async (path, body, arn) => {
    const res = await handler({
      rawPath: path,
      body: JSON.stringify(body),
      isBase64Encoded: false,
      requestContext: { http: { method: 'POST' }, authorizer: { iam: { userArn: arn } } },
    })
    return { status: res.statusCode, body: res.body ? JSON.parse(res.body) : undefined }
  }
  const newKey = async () => (await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)).body.keyId
  return { kms, store, call, newKey }
}

const message = (n) => bytesToHex(new Uint8Array(randomBytes(n)))

test('a key created then used signs as its address', async () => {
  const { call } = setup()
  const created = await call('/keys', { grantRef: '0xabc:11155420', managedAddress: MANAGED }, CREATE)
  assert.equal(created.status, 201)
  assert.match(created.body.address, /^0x[0-9a-fA-F]{40}$/)
  const raw = message(32)
  const signed = await call('/sign', { keyId: created.body.keyId, message: raw, runRef: 'run:1:0' }, SIGN)
  assert.equal(signed.status, 200)
  const recovered = await recoverAddress({
    hash: hashMessage({ raw: hexToBytes(raw) }),
    signature: signed.body.signature,
  })
  assert.equal(recovered, created.body.address)
})

test('the key is tagged with its grant and its managed account, lowercased', async () => {
  const { kms, call } = setup()
  const created = await call('/keys', { grantRef: '0xabc:11155420', managedAddress: MANAGED }, CREATE)
  const { tags } = kms.keys.get(created.body.keyId)
  assert.equal(tags.grantRef, '0xabc:11155420')
  assert.equal(tags.managedAddress, MANAGED.toLowerCase())
})

test('a key needs a managed account to be created', async () => {
  const { kms, call } = setup()
  const missing = await call('/keys', { grantRef: 'g' }, CREATE)
  assert.deepEqual(missing, { status: 400, body: { error: 'missing_managedAddress' } })
  const bad = await call('/keys', { grantRef: 'g', managedAddress: '0x1234' }, CREATE)
  assert.deepEqual(bad, { status: 400, body: { error: 'invalid_managedAddress' } })
  assert.ok(!kms.calls.includes('createKey'))
})

// Keys made before /keys took managedAddress have none. Made in KMS directly, as an earlier
// container would have, so this handler hasn't cached it.
async function untaggedKey({ kms }) {
  const { keyId } = await kms.createKey({ grantRef: 'g' })
  delete kms.keys.get(keyId).tags.managedAddress
  return keyId
}

test('/keys/tag tags a key that has no managed account', async () => {
  const s = setup()
  const keyId = await untaggedKey(s)
  const res = await s.call('/keys/tag', { keyId, managedAddress: OTHER_MANAGED }, CREATE)
  assert.equal(res.status, 204)
  assert.equal(s.kms.keys.get(keyId).tags.managedAddress, OTHER_MANAGED)
})

test('/keys/tag with the same managed account again answers 204 and changes nothing', async () => {
  const { kms, call, newKey } = setup()
  const keyId = await newKey()
  kms.calls.length = 0
  const res = await call('/keys/tag', { keyId, managedAddress: MANAGED.toUpperCase().replace('0X', '0x') }, CREATE)
  assert.equal(res.status, 204)
  assert.ok(!kms.calls.includes('tagManagedAddress'))
})

test('/keys/tag never changes a managed account once set', async () => {
  const { kms, call, newKey } = setup()
  const keyId = await newKey()
  const res = await call('/keys/tag', { keyId, managedAddress: OTHER_MANAGED }, CREATE)
  assert.deepEqual(res, { status: 409, body: { error: 'already_tagged' } })
  assert.equal(kms.keys.get(keyId).tags.managedAddress, MANAGED.toLowerCase())
})

test('/keys/tag answers 404 for another environment’s key, an unknown one, or one not the signer’s', async () => {
  const s = setup({ ENVIRONMENT: 'staging' })
  const keyId = await untaggedKey(s)
  s.kms.keys.get(keyId).tags.environment = 'production'
  assert.equal((await s.call('/keys/tag', { keyId, managedAddress: MANAGED }, CREATE)).status, 404)
  s.kms.keys.get(keyId).tags = { environment: 'staging' }
  assert.equal((await s.call('/keys/tag', { keyId, managedAddress: MANAGED }, CREATE)).status, 404)
  assert.equal((await s.call('/keys/tag', { keyId: 'nope', managedAddress: MANAGED }, CREATE)).status, 404)
  assert.ok(!s.kms.calls.includes('tagManagedAddress'))
})

test('/keys/tag is the create caller’s only', async () => {
  const s = setup()
  const keyId = await untaggedKey(s)
  assert.equal((await s.call('/keys/tag', { keyId, managedAddress: MANAGED }, SIGN)).status, 403)
})

test('a signature is logged with the key’s managed account, read once per key', async () => {
  const s = setup()
  const keyId = await untaggedKey(s)
  await s.call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)
  assert.equal(s.store.log[0].managedAddress, null)
  await s.call('/keys/tag', { keyId, managedAddress: MANAGED }, CREATE)
  s.kms.calls.length = 0
  await s.call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)
  await s.call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)
  assert.equal(s.store.log[2].managedAddress, MANAGED.toLowerCase())
  assert.equal(s.kms.calls.filter((c) => c === 'getTags').length, 1)
  assert.equal(s.kms.calls.filter((c) => c === 'getPublicKey').length, 0, 'the public key stays cached')
})

test('a 33-byte message is refused before KMS or the store', async () => {
  const { kms, store, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  kms.calls.length = 0
  const res = await call('/sign', { keyId: created.body.keyId, message: message(33), runRef: 'r' }, SIGN)
  assert.equal(res.status, 400)
  assert.deepEqual(kms.calls, [])
  assert.deepEqual(store.calls, [])
})

test('a 48-byte message signs', async () => {
  const { call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const res = await call('/sign', { keyId: created.body.keyId, message: message(48), runRef: 'r' }, SIGN)
  assert.equal(res.status, 200)
})

test('the sign over the hourly limit answers 429 and KMS signs nothing', async () => {
  const { kms, store, call } = setup({ SIGN_LIMIT_PER_HOUR: '600' })
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const keyId = created.body.keyId
  store.counts.set(`rate#${keyId}#2026-12-18T10`, 600)
  kms.calls.length = 0
  const res = await call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)
  assert.equal(res.status, 429)
  assert.deepEqual(res.body, { error: 'rate_limited' })
  assert.ok(!kms.calls.includes('sign'))
})

test('the limit defaults to 600 an hour', async () => {
  const { store, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const keyId = created.body.keyId
  store.counts.set(`rate#${keyId}#2026-12-18T10`, 599)
  assert.equal((await call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)).status, 200)
  assert.equal((await call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)).status, 429)
})

test('every signature is logged once', async () => {
  const { store, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const raw = message(48)
  await call('/sign', { keyId: created.body.keyId, message: raw, runRef: 'run:7:1' }, SIGN)
  assert.equal(store.log.length, 1)
  const entry = store.log[0]
  assert.equal(entry.keyId, created.body.keyId)
  assert.equal(entry.message, raw)
  assert.equal(entry.length, 48)
  assert.equal(entry.runRef, 'run:7:1')
  assert.equal(entry.callerArn, SIGN)
  assert.equal(entry.at, '2026-12-18T10:15:00.000Z')
})

test('a signature that could not be logged is not returned', async () => {
  const { store, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  store.logSignature = async () => {
    throw new Error('DynamoDB down')
  }
  const res = await call('/sign', { keyId: created.body.keyId, message: message(32), runRef: 'r' }, SIGN)
  assert.equal(res.status, 500)
  assert.equal(res.body.signature, undefined)
})

test('callers reach only their own routes', async () => {
  const { call } = setup()
  assert.equal((await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, SIGN)).status, 403)
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const keyId = created.body.keyId
  assert.equal((await call('/sign', { keyId, message: message(32), runRef: 'r' }, CREATE)).status, 403)
  assert.equal((await call('/keys/disable', { keyId }, SIGN)).status, 403)
  assert.equal(
    (await call('/sign', { keyId, message: message(32), runRef: 'r' }, 'arn:aws:iam::1:user/other')).status,
    403,
  )
})

test('a disabled key signs nothing, and disabling again answers 204', async () => {
  const { kms, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const keyId = created.body.keyId
  assert.equal((await call('/keys/disable', { keyId }, CREATE)).status, 204)
  assert.equal(kms.keys.get(keyId).state, 'PendingDeletion')
  assert.equal((await call('/keys/disable', { keyId }, CREATE)).status, 204)
  assert.equal((await call('/sign', { keyId, message: message(32), runRef: 'r' }, SIGN)).status, 404)
})

test('a key KMS reports disabled answers 404', async () => {
  const { kms, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  kms.keys.get(created.body.keyId).state = 'Disabled'
  const res = await call('/sign', { keyId: created.body.keyId, message: message(32), runRef: 'r' }, SIGN)
  assert.equal(res.status, 404)
})

test('an unknown key answers 404', async () => {
  const { call } = setup()
  const res = await call('/sign', { keyId: 'nope', message: message(32), runRef: 'r' }, SIGN)
  assert.equal(res.status, 404)
})

test('a sign without runRef is refused', async () => {
  const { call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const res = await call('/sign', { keyId: created.body.keyId, message: message(32) }, SIGN)
  assert.equal(res.status, 400)
})

// Seed recovers a signer's public key before each data item by personal_signing this fixed
// message (@seedprotocol/publish createSignedDataItemWithAccount).
const SEED_RECOVERY = bytesToHex(new TextEncoder().encode('seed-recovery'))

test('Seed’s fixed recovery message signs and is logged with its length', async () => {
  const { store, call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const res = await call('/sign', { keyId: created.body.keyId, message: SEED_RECOVERY, runRef: 'r' }, SIGN)
  assert.equal(res.status, 200)
  const recovered = await recoverAddress({
    hash: hashMessage({ raw: hexToBytes(SEED_RECOVERY) }),
    signature: res.body.signature,
  })
  assert.equal(recovered, created.body.address)
  assert.equal(store.log[0].length, 13)
})

test('any other 13-byte message is refused', async () => {
  const { call } = setup()
  const created = await call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const other = bytesToHex(new TextEncoder().encode('seed-recoverx'))
  const res = await call('/sign', { keyId: created.body.keyId, message: other, runRef: 'r' }, SIGN)
  assert.equal(res.status, 400)
})

// /sign with a UserOp (permapress 0319).

function policySetup(mode, env = {}) {
  const s = setup(policyEnv({ POLICY_MODE: mode, ...env }))
  const logged = []
  const original = console.log
  console.log = (line, ...rest) => {
    if (typeof line === 'string' && line.startsWith(POLICY_REFUSAL_MARKER)) logged.push(JSON.parse(line.slice(POLICY_REFUSAL_MARKER.length + 1)))
    else original(line, ...rest)
  }
  s.markers = logged
  s.restore = () => {
    console.log = original
  }
  return s
}

async function signUserOp(s, op, runRef = 'run:46:1') {
  const keyId = await s.newKey()
  const res = await s.call('/sign', { keyId, runRef, userOp: op }, SIGN)
  return { keyId, res }
}

const goodOp = (fields) => userOpFor(MANAGED.toLowerCase(), fields)

test('a UserOp that holds every rule is signed and logged with its decoded fields', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const { res } = await signUserOp(s, goodOp())
  assert.equal(res.status, 200)
  const hash = userOpHash(parseUserOp(goodOp()), { entryPoint: ENTRY_POINT, chainId: BigInt(CHAIN_ID) })
  const entry = s.store.log[0]
  assert.equal(entry.message, hash)
  assert.equal(entry.length, 32)
  assert.equal(entry.userOp.sender, MANAGED.toLowerCase())
  assert.equal(entry.userOp.selector, '0xa1263421')
  assert.equal(entry.userOp.nonceKeyPart, 1)
  assert.equal(entry.userOp.paymaster, PAYMASTER)
  assert.equal(entry.userOp.mostCost, mostCost(parseUserOp(goodOp())).toString())
  assert.equal(entry.wouldRefuse, undefined)
  assert.equal(entry.refused, undefined)
  assert.deepEqual(s.markers, [])
})

test('the signature recovers to the key’s address', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const created = await s.call('/keys', { grantRef: 'g', managedAddress: MANAGED }, CREATE)
  const op = goodOp()
  const res = await s.call('/sign', { keyId: created.body.keyId, runRef: 'run:46:1', userOp: op }, SIGN)
  const hash = userOpHash(parseUserOp(op), { entryPoint: ENTRY_POINT, chainId: BigInt(CHAIN_ID) })
  const recovered = await recoverAddress({ hash: hashMessage({ raw: hexToBytes(hash) }), signature: res.body.signature })
  assert.equal(recovered, created.body.address)
})

test('enforce: a broken rule answers 422 with the rule, signs nothing, logs and marks it', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const { keyId, res } = await signUserOp(s, goodOp({ sender: OTHER_MANAGED }))
  assert.deepEqual(res, { status: 422, body: { error: 'policy_sender' } })
  assert.ok(!s.kms.calls.includes('sign'))
  assert.ok(!s.store.calls.includes('chargeBudgets'), 'a refused UserOp is charged nothing')
  assert.equal(s.store.log[0].refused, 'policy_sender')
  assert.equal(s.store.log[0].signature, undefined)
  assert.equal(s.store.log[0].userOp.sender, OTHER_MANAGED)
  assert.equal(s.markers[0].rule, 'policy_sender')
  assert.equal(s.markers[0].mode, 'enforce')
  assert.equal(s.store.counts.get(`rate#${keyId}#2026-12-18T10`), 1, 'a refusal counts against the hourly limit')
})

test('enforce: over the key’s budget answers 422 policy_budget and charges nothing', async (t) => {
  const cost = mostCost(parseUserOp(goodOp()))
  const s = policySetup('enforce', { KEY_SPEND_PER_HOUR: String(cost * 2n) })
  t.after(s.restore)
  const keyId = await s.newKey()
  const sign = () => s.call('/sign', { keyId, runRef: 'run:46:1', userOp: goodOp() }, SIGN)
  assert.equal((await sign()).status, 200)
  assert.equal((await sign()).status, 200)
  assert.deepEqual(await sign(), { status: 422, body: { error: 'policy_budget' } })
  assert.equal(s.store.spend.get(`spend#key#${keyId}#2026-12-18T10`), cost * 2n)
  assert.equal(s.markers.at(-1).overBudget, 'key')
})

test('enforce: the environment’s budget is shared by every key', async (t) => {
  const cost = mostCost(parseUserOp(goodOp()))
  const s = policySetup('enforce', { ENV_SPEND_PER_HOUR: String(cost) })
  t.after(s.restore)
  assert.equal((await signUserOp(s, goodOp())).res.status, 200)
  assert.deepEqual((await signUserOp(s, goodOp())).res, { status: 422, body: { error: 'policy_budget' } })
})

test('report: a broken rule still signs, logged and marked as wouldRefuse', async (t) => {
  const s = policySetup('report')
  t.after(s.restore)
  const { res } = await signUserOp(s, goodOp({ maxFeePerGas: '99999999' }))
  assert.equal(res.status, 200)
  assert.equal(s.store.log[0].wouldRefuse, 'policy_gas')
  assert.equal(s.store.log[0].refused, undefined)
  assert.ok(s.store.log[0].signature)
  assert.ok(s.store.calls.includes('chargeBudgets'), 'report charges the budgets whatever the rules say')
  assert.deepEqual(s.markers[0].failed, ['policy_gas'])
  assert.equal(s.markers[0].mode, 'report')
})

test('report: over budget still signs, marked policy_budget', async (t) => {
  const s = policySetup('report', { ENV_SPEND_PER_HOUR: '1' })
  t.after(s.restore)
  const { res } = await signUserOp(s, goodOp())
  assert.equal(res.status, 200)
  assert.equal(s.store.log[0].wouldRefuse, 'policy_budget')
})

test('an anchor is checked by every rule but the nonce key', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const { res } = await signUserOp(s, goodOp({ runRef: 'random' }), 'anchor:12:1')
  assert.equal(res.status, 200)
  assert.equal(s.store.log[0].userOp.nonceKeyPart, 'unchecked')
  assert.equal(s.store.log[0].runRef, 'anchor:12:1')
  const publish = await signUserOp(s, goodOp({ runRef: 'random' }), 'run:46:1')
  assert.deepEqual(publish.res, { status: 422, body: { error: 'policy_nonce_key' } })
})

test('a bare 32-byte hash still signs blind beside the policy', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const keyId = await s.newKey()
  const res = await s.call('/sign', { keyId, runRef: 'r', message: message(32) }, SIGN)
  assert.equal(res.status, 200)
  assert.equal(s.store.log[0].userOp, undefined)
})

test('a UserOp is refused before KMS when malformed, sent with a message, or the policy is off or broken', async (t) => {
  const s = policySetup('enforce')
  t.after(s.restore)
  const keyId = await s.newKey()
  s.kms.calls.length = 0
  const bad = await s.call('/sign', { keyId, runRef: 'r', userOp: { ...goodOp(), nonce: '0x1' } }, SIGN)
  assert.deepEqual(bad, { status: 400, body: { error: 'invalid_user_op_nonce' } })
  const both = await s.call('/sign', { keyId, runRef: 'r', userOp: goodOp(), message: message(32) }, SIGN)
  assert.deepEqual(both, { status: 400, body: { error: 'message_or_user_op' } })
  assert.deepEqual(s.kms.calls, [])

  const off = setup()
  const offKey = await off.newKey()
  const unsupported = await off.call('/sign', { keyId: offKey, runRef: 'r', userOp: goodOp() }, SIGN)
  assert.deepEqual(unsupported, { status: 400, body: { error: 'user_op_unsupported' } })

  const broken = setup(policyEnv({ EXECUTOR: 'nope' }))
  const brokenKey = await broken.newKey()
  const original = console.error
  console.error = () => {}
  t.after(() => {
    console.error = original
  })
  const misconfigured = await broken.call('/sign', { keyId: brokenKey, runRef: 'r', userOp: goodOp() }, SIGN)
  assert.deepEqual(misconfigured, { status: 500, body: { error: 'policy_config' } })
  assert.equal((await broken.call('/sign', { keyId: brokenKey, runRef: 'r', message: message(32) }, SIGN)).status, 200)
})
