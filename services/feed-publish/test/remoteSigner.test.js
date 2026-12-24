import { test } from 'node:test'
import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { createServer } from 'node:http'
import { ethers } from 'ethers'
import { isSeedSigner } from '@seedprotocol/publish'
import { createThirdwebClient, defineChain } from 'thirdweb'
import { ENTRYPOINT_ADDRESS_v0_6, signUserOp } from 'thirdweb/wallets/smart'
// viem comes with @seedprotocol/publish; its hash stands in for the EntryPoint's, apart from ours.
import { getUserOperationHash } from 'viem/account-abstraction'
import {
  remoteSessionKey,
  signerClient,
  signerClientFromEnv,
  sessionKeyFromBody,
  SignerRateLimited,
  SignerRefused,
  SignerUnavailable,
  SignerKeyGone,
  userOpPayload,
} from '../src/remoteSigner.js'
import { userOpHashV06 } from '../src/userOpHash.js'
import { publishErrorResponse } from '../src/errors.js'

const ADDRESS = '0x00000000000000000000000000000000000000aa'
const CHAIN_ID = 11155420
const POLICY = { entryPoint: ENTRYPOINT_ADDRESS_v0_6, chainId: CHAIN_ID }

function recordingSign(answer = '0xsig') {
  const calls = []
  const sign = async (payload, runRef) => {
    calls.push({ payload, runRef })
    return answer
  }
  return { calls, sign }
}

function remote(sign, runRef = 'r', address = ADDRESS) {
  return remoteSessionKey({ address, sign, runRef, ...POLICY })
}

// A UserOp shaped like a session key's publish: a nonce under a 192-bit key, a paymaster.
const USER_OP = {
  sender: '0x93aB750a8a227ac3E69A52899d5DD9E047c21433',
  nonce: (BigInt(ethers.keccak256(ethers.toUtf8Bytes('seed-publish-nonce-key:run:123:1'))) >> 64n) << 64n,
  initCode: '0x',
  callData: `0xb61d27f6${'00'.repeat(96)}`,
  callGasLimit: 3_943_828n,
  verificationGasLimit: 121_326n,
  preVerificationGas: 122_223n,
  maxFeePerGas: 1_000_300n,
  maxPriorityFeePerGas: 1_000_000n,
  paymasterAndData: `0x6442f4729ee8c890d310ef92845d43184a12ee6a${'ab'.repeat(97)}`,
  signature: '0x',
}

const ENTRY_POINT_ABI = new ethers.Interface([
  'function getUserOpHash((address sender, uint256 nonce, bytes initCode, bytes callData, uint256 callGasLimit, uint256 verificationGasLimit, uint256 preVerificationGas, uint256 maxFeePerGas, uint256 maxPriorityFeePerGas, bytes paymasterAndData, bytes signature) userOp) view returns (bytes32)',
])

/** A JSON-RPC server that answers EntryPoint v0.6's getUserOpHash as the chain would. */
async function fakeEntryPointRpc(t) {
  const server = createServer((req, res) => {
    let raw = ''
    req.on('data', (chunk) => {
      raw += chunk
    })
    req.on('end', () => {
      const body = JSON.parse(raw)
      const answer = (call) => {
        if (call.method === 'eth_chainId') return { jsonrpc: '2.0', id: call.id, result: ethers.toBeHex(CHAIN_ID) }
        if (call.method !== 'eth_call') return { jsonrpc: '2.0', id: call.id, error: { code: -32601, message: call.method } }
        const [op] = ENTRY_POINT_ABI.decodeFunctionData('getUserOpHash', call.params[0].data)
        const hash = getUserOperationHash({
          chainId: CHAIN_ID,
          entryPointAddress: call.params[0].to,
          entryPointVersion: '0.6',
          userOperation: { ...op.toObject(), signature: '0x' },
        })
        return { jsonrpc: '2.0', id: call.id, result: ENTRY_POINT_ABI.encodeFunctionResult('getUserOpHash', [hash]) }
      }
      res.setHeader('content-type', 'application/json')
      res.end(JSON.stringify(Array.isArray(body) ? body.map(answer) : answer(body)))
    })
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  t.after(() => server.close())
  return `http://127.0.0.1:${server.address().port}`
}

async function thirdwebSigns(t, adminAccount, userOp = USER_OP) {
  const rpc = await fakeEntryPointRpc(t)
  return signUserOp({
    client: createThirdwebClient({ clientId: 'test' }),
    chain: defineChain({ id: CHAIN_ID, rpc }),
    entrypointAddress: ENTRYPOINT_ADDRESS_v0_6,
    adminAccount,
    userOp,
  })
}

test('thirdweb’s signUserOp reaches the signer as the UserOp, which hashes as the EntryPoint does', async (t) => {
  const wallet = ethers.Wallet.createRandom()
  const { calls, sign } = recordingSign()
  const real = async (payload, runRef) => {
    await sign(payload, runRef)
    return wallet.signMessage(ethers.getBytes(userOpHashV06(payload.userOp, ENTRYPOINT_ADDRESS_v0_6, CHAIN_ID)))
  }
  const { personalAccount } = remoteSessionKey({ address: wallet.address, sign: real, runRef: 'run:123:1', ...POLICY })
  const signed = await thirdwebSigns(t, personalAccount)
  assert.equal(calls.length, 1)
  const { payload, runRef } = calls[0]
  assert.equal(runRef, 'run:123:1')
  assert.equal(payload.message, undefined, 'the hash alone is never sent')
  assert.equal(payload.userOp.nonce, USER_OP.nonce.toString())
  assert.equal(payload.userOp.callGasLimit, '3943828')
  assert.equal(payload.userOp.paymasterAndData, USER_OP.paymasterAndData)
  assert.deepEqual(Object.keys(payload.userOp).sort(), [
    'callData',
    'callGasLimit',
    'initCode',
    'maxFeePerGas',
    'maxPriorityFeePerGas',
    'nonce',
    'paymasterAndData',
    'preVerificationGas',
    'sender',
    'verificationGasLimit',
  ])
  const hash = getUserOperationHash({
    chainId: CHAIN_ID,
    entryPointAddress: ENTRYPOINT_ADDRESS_v0_6,
    entryPointVersion: '0.6',
    userOperation: USER_OP,
  })
  assert.equal(ethers.verifyMessage(ethers.getBytes(hash), signed.signature), wallet.address)
})

test('a UserOp that doesn’t hash to the message is never sent', async () => {
  const { calls, sign } = recordingSign()
  const { personalAccount } = remote(sign)
  const originalMessage = JSON.stringify(USER_OP, (_k, v) => (typeof v === 'bigint' ? v.toString() : v))
  const raw = new Uint8Array(randomBytes(32))
  await assert.rejects(personalAccount.signMessage({ message: { raw }, originalMessage }), (err) => {
    assert.ok(err instanceof SignerUnavailable)
    assert.match(err.message, /doesn’t hash to it/)
    return true
  })
  // On another chain the same UserOp hashes differently.
  const otherChain = userOpHashV06(
    JSON.parse(originalMessage),
    ENTRYPOINT_ADDRESS_v0_6,
    10,
  )
  await assert.rejects(
    personalAccount.signMessage({ message: { raw: otherChain }, originalMessage }),
    SignerUnavailable,
  )
  assert.equal(calls.length, 0)
})

test('a 32-byte message without its UserOp is refused and nothing is sent', async () => {
  const { calls, sign } = recordingSign()
  const { personalAccount } = remote(sign)
  await assert.rejects(personalAccount.signMessage({ message: { raw: new Uint8Array(32) } }), (err) => {
    assert.ok(err instanceof SignerUnavailable)
    assert.match(err.message, /without its UserOp/)
    return true
  })
  await assert.rejects(
    personalAccount.signMessage({ message: { raw: new Uint8Array(32) }, originalMessage: '{"sender":1}' }),
    /didn’t parse/,
  )
  assert.equal(calls.length, 0)
})

test('userOpPayload sends integers as decimal strings whatever thirdweb wrote', () => {
  const op = { ...USER_OP, nonce: '0x10', callGasLimit: 5 }
  const hash = userOpHashV06(
    { ...op, nonce: '16', callGasLimit: '5' },
    ENTRYPOINT_ADDRESS_v0_6,
    CHAIN_ID,
  )
  const { userOp } = userOpPayload(ethers.getBytes(hash), op, POLICY)
  assert.equal(userOp.nonce, '16')
  assert.equal(userOp.callGasLimit, '5')
})

test('a 48-byte data item hash goes as a raw message with the run', async () => {
  const { calls, sign } = recordingSign('0xabc')
  const { personalAccount, seedSigner } = remote(sign, 'run:4:1')
  const raw = new Uint8Array(randomBytes(48))
  assert.equal(await personalAccount.signMessage({ message: { raw } }), '0xabc')
  assert.equal(await seedSigner.signMessage({ message: { raw: ethers.hexlify(raw) } }), '0xabc')
  assert.deepEqual([...calls[0].payload.message], [...raw])
  assert.deepEqual([...calls[1].payload.message], [...raw])
  assert.equal(calls[0].runRef, 'run:4:1')
})

test('a string message is refused: only raw is expected', async () => {
  const { calls, sign } = recordingSign()
  const { personalAccount, seedSigner } = remote(sign)
  await assert.rejects(personalAccount.signMessage({ message: 'hello' }), /raw messages only/)
  await assert.rejects(seedSigner.signMessage({ message: 'hello' }), /raw messages only/)
  assert.equal(calls.length, 0)
})

test('typed data and transactions are refused', async () => {
  const { sign } = recordingSign()
  const { personalAccount, seedSigner } = remote(sign)
  const refused = { message: 'remote session keys sign raw messages only' }
  await assert.rejects(personalAccount.signTypedData({}), refused)
  await assert.rejects(personalAccount.sendTransaction({}), refused)
  await assert.rejects(seedSigner.signTypedData({ domain: {}, types: {}, message: {} }), refused)
})

test('seedSigner is a Seed signer with the key’s address', () => {
  const { sign } = recordingSign()
  const { seedSigner, personalAccount } = remote(sign)
  assert.ok(isSeedSigner(seedSigner))
  assert.equal(seedSigner.address, ADDRESS)
  assert.equal(personalAccount.address, ADDRESS)
})

test('backed by a real key, a data item signs as the key’s address', async () => {
  const wallet = ethers.Wallet.createRandom()
  const sign = async ({ message }) => wallet.signMessage(message)
  const { personalAccount, seedSigner } = remote(sign, 'r', wallet.address)
  const raw = new Uint8Array(randomBytes(48))
  assert.equal(ethers.verifyMessage(raw, await personalAccount.signMessage({ message: { raw } })), wallet.address)
  assert.equal(ethers.verifyMessage(raw, await seedSigner.signMessage({ message: { raw } })), wallet.address)
})

test('a body names exactly one kind of session key', () => {
  const local = { sessionKeyPrivateKey: `0x${'11'.repeat(32)}` }
  const remote = { sessionKey: { keyId: 'key-1', address: ADDRESS } }
  assert.deepEqual(sessionKeyFromBody(local), { sessionKey: { privateKey: local.sessionKeyPrivateKey } })
  assert.deepEqual(sessionKeyFromBody(remote), { sessionKey: { keyId: 'key-1', address: ADDRESS } })
  assert.equal(sessionKeyFromBody({ ...local, ...remote }).status, 400)
  assert.equal(sessionKeyFromBody({}).status, 400)
  assert.equal(sessionKeyFromBody({ sessionKey: { keyId: 'key-1' } }).status, 400)
  assert.equal(sessionKeyFromBody({ sessionKey: { keyId: '', address: ADDRESS } }).status, 400)
})

const credentials = { accessKeyId: 'AKIDEXAMPLE', secretAccessKey: 'secret' }

function fakeFetch(respond) {
  const requests = []
  const fetch = async (url, init) => {
    requests.push({ url, init })
    return respond(url, init)
  }
  return { requests, fetch }
}

test('signerClient sends a SigV4-signed /sign and returns the signature', async () => {
  const { requests, fetch } = fakeFetch(() => new Response(JSON.stringify({ signature: '0xfeed' }), { status: 200 }))
  const client = signerClient({
    url: 'https://abc.lambda-url.us-east-1.on.aws/',
    region: 'us-east-1',
    credentials,
    fetch,
  })
  const sig = await client.sign('key-1', { message: new Uint8Array([1, 2, 3]) }, 'run:9:1')
  assert.equal(sig, '0xfeed')
  const [{ url, init }] = requests
  assert.equal(url, 'https://abc.lambda-url.us-east-1.on.aws/sign')
  assert.equal(init.method, 'POST')
  assert.match(init.headers.authorization, /^AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE\/\d{8}\/us-east-1\/lambda\/aws4_request/)
  assert.ok(init.headers['x-amz-content-sha256'])
  assert.deepEqual(JSON.parse(init.body), { keyId: 'key-1', message: '0x010203', runRef: 'run:9:1' })
})

test('signerClient sends a UserOp as itself', async () => {
  const { requests, fetch } = fakeFetch(() => new Response(JSON.stringify({ signature: '0xfeed' }), { status: 200 }))
  const client = signerClient({ url: 'http://127.0.0.1:1990', region: 'us-east-1', credentials, fetch })
  const userOp = { sender: ADDRESS, nonce: '1' }
  await client.sign('key-1', { userOp }, 'run:9:1')
  assert.deepEqual(JSON.parse(requests[0].init.body), { keyId: 'key-1', userOp, runRef: 'run:9:1' })
})

test('a policy refusal is SignerRefused with its rule; any other 422 is unavailable', async () => {
  const call = (body) => {
    const { fetch } = fakeFetch(() => new Response(JSON.stringify(body), { status: 422 }))
    return signerClient({ url: 'http://127.0.0.1:1990', region: 'us-east-1', credentials, fetch }).sign(
      'key-1',
      { userOp: {} },
      'r',
    )
  }
  await assert.rejects(call({ error: 'policy_gas' }), (err) => {
    assert.ok(err instanceof SignerRefused)
    assert.equal(err.rule, 'policy_gas')
    assert.equal(err.code, 'KEY_SIGNER_REFUSED')
    return true
  })
  await assert.rejects(call({ error: 'something' }), SignerUnavailable)
})

test('signerClient maps the signer’s answers to errors', async () => {
  const cases = [
    [() => new Response('{"error":"rate_limited"}', { status: 429 }), SignerRateLimited],
    [() => new Response('{"error":"key_unavailable"}', { status: 404 }), SignerKeyGone],
    [() => new Response('{}', { status: 500 }), SignerUnavailable],
    [() => new Response('{}', { status: 403 }), SignerUnavailable],
    [
      () => {
        throw new TypeError('fetch failed')
      },
      SignerUnavailable,
    ],
  ]
  for (const [respond, cls] of cases) {
    const { fetch } = fakeFetch(respond)
    const client = signerClient({ url: 'http://127.0.0.1:1990', region: 'us-east-1', credentials, fetch })
    await assert.rejects(client.sign('key-1', { message: new Uint8Array(48) }, 'r'), cls)
  }
})

test('signer failures say nothing was published, so Try again sends it again', () => {
  for (const err of [new SignerUnavailable('down'), new SignerRateLimited()]) {
    const { status, body } = publishErrorResponse(err)
    assert.equal(status, 503)
    assert.equal(body.code, err.code)
    assert.equal(body.outcome, undefined)
  }
  // Seed may hand back only the error's fields after its publish actor caught it.
  const wrapped = { name: 'Error', message: 'x', cause: { code: 'KEY_SIGNER_UNAVAILABLE' } }
  assert.equal(publishErrorResponse(wrapped).status, 503)
})

test('over the hour’s spending budget is a 503: Try again after the hour publishes it', () => {
  const { status, body } = publishErrorResponse(new SignerRefused('policy_budget'))
  assert.equal(status, 503)
  assert.equal(body.code, 'KEY_SIGNER_REFUSED')
  assert.equal(body.rule, 'policy_budget')
  assert.match(body.error, /hourly spending limit/)
})

test('any other policy refusal is a 422 naming the rule, wrapped or not', () => {
  for (const err of [new SignerRefused('policy_call'), { message: 'x', cause: new SignerRefused('policy_call') }]) {
    const { status, body } = publishErrorResponse(err)
    assert.equal(status, 422)
    assert.equal(body.rule, 'policy_call')
    assert.equal(body.error, 'The key signer refused this publish. Support has been alerted.')
  }
})

test('a key the signer no longer has needs renewing', () => {
  const { status, body } = publishErrorResponse(new SignerKeyGone())
  assert.equal(status, 409)
  assert.match(body.error, /Turn on again to renew it/)
})

const SEED_RECOVERY = new TextEncoder().encode('seed-recovery')

test('Seed’s recovery message is signed once per key and reused', async () => {
  const { calls, sign } = recordingSign('0xrecovered')
  const address = '0x00000000000000000000000000000000000000ab'
  const first = remote(sign, 'run:1:1', address)
  const second = remote(sign, 'run:2:1', address)
  const raw = ethers.hexlify(SEED_RECOVERY)
  assert.equal(await first.seedSigner.signMessage({ message: { raw } }), '0xrecovered')
  assert.equal(await second.seedSigner.signMessage({ message: { raw } }), '0xrecovered')
  assert.equal(calls.length, 1)
  assert.deepEqual([...calls[0].payload.message], [...SEED_RECOVERY])
})

// Seed's attemptStatusAfterFailedSend reads `message details code` of each error in the cause
// chain, and calls a send not sent when that text says the signer refused.
const SEED_NOT_SENT = /user (rejected|denied)|ACTION_REJECTED|\b4001\b/i

test('Seed reads a signer failure as not sent, so Try again can send under the same key', () => {
  for (const err of [new SignerUnavailable('down'), new SignerRateLimited(), new SignerKeyGone(), new SignerRefused('policy_gas')]) {
    const text = `${err.message} ${err.details ?? ''} ${err.code ?? ''}`
    assert.match(text, SEED_NOT_SENT, err.name)
  }
})

const SIGNER_ENV = {
  KEY_SIGNER_URL: 'https://abc123.lambda-url.eu-west-1.on.aws/',
  KEY_SIGNER_REGION: 'eu-west-1',
  KEY_SIGNER_SIGN_ACCESS_KEY_ID: 'AKIDEXAMPLE',
  KEY_SIGNER_SIGN_SECRET_ACCESS_KEY: 'secret',
}

test('the signer client needs all of its env once KEY_SIGNER_URL is set', () => {
  assert.equal(signerClientFromEnv({}), null)
  assert.equal(signerClientFromEnv({ ...SIGNER_ENV, KEY_SIGNER_URL: ' ' }), null)
  assert.equal(typeof signerClientFromEnv(SIGNER_ENV).sign, 'function')
  for (const name of Object.keys(SIGNER_ENV).filter((n) => n !== 'KEY_SIGNER_URL')) {
    for (const value of [undefined, '', ' ']) {
      assert.throws(() => signerClientFromEnv({ ...SIGNER_ENV, [name]: value }), new RegExp(`${name} is unset`))
    }
  }
})
