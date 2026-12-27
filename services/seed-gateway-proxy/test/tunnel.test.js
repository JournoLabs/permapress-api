import assert from 'node:assert/strict'
import { once } from 'node:events'
import { after, afterEach, before, beforeEach, test } from 'node:test'
import { createGatewayProxy, serveTunnel } from '@seedprotocol/gateway-hyper'
import DHT from 'hyperdht'
import createTestnet from 'hyperdht/testnet.js'
import { createApp } from '../src/app.js'
import { createTunnel } from '../src/tunnel.js'
import { MOUNT, serve } from './proxyProcess.js'

// gateway-hyper itself, over a DHT on loopback, so an upgrade that uses more of the response than
// UpstreamAnswer has fails here.
const RAW = `/raw/${'a'.repeat(43)}`
const TIMEOUT_MS = 1000

let testnet
let gateway
let publicGateway
let operator
let app
let base
let sessions
let closed
let arrived
let abandoned
let release

const until = async (check) => {
  const deadline = Date.now() + 5000
  while (!check()) {
    assert.ok(Date.now() < deadline, 'timed out')
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
}

const keyPair = DHT.keyPair()
const startOperator = () =>
  serveTunnel({ upstream: gateway.url, keyPair, bootstrap: testnet.bootstrap })

before(async () => {
  testnet = await createTestnet(3)
  gateway = await serve((req, res) => {
    arrived.push(req.url)
    res.once('close', () => {
      if (!res.writableEnded) abandoned.push(req.url)
    })
    if (req.url.startsWith('/held')) release.push(() => res.end('released'))
    else if (req.url === RAW) res.writeHead(404, { 'X-Operator': 'yes' }).end('not held')
    else res.writeHead(200, { 'X-Operator': 'yes' }).end('ok')
  })
  publicGateway = await serve((req, res) => res.end('settled'))
  operator = await startOperator()
})

after(async () => {
  await operator?.close()
  gateway?.close()
  publicGateway?.close()
  await testnet?.destroy()
})

let tunnel
beforeEach(async () => {
  sessions = 0
  closed = 0
  arrived = []
  abandoned = []
  release = []
  tunnel = createTunnel(() => {
    sessions += 1
    const proxy = createGatewayProxy({
      key: operator.key,
      mountPath: MOUNT,
      bootstrap: testnet.bootstrap,
    })
    return {
      handleNode: proxy.handleNode,
      close: () => {
        closed += 1
        return proxy.close()
      },
    }
  })
  app = createApp({
    upstream: tunnel,
    publicRawBase: publicGateway.url,
    forwardTimeoutMs: TIMEOUT_MS,
    uploadTimeoutMs: 5000,
  }).listen(0, '127.0.0.1')
  await once(app, 'listening')
  base = `http://127.0.0.1:${app.address().port}${MOUNT}`
  // The first request opens the session, which can take longer than the short timeout.
  assert.equal((await fetch(`${base}/warm`, { method: 'POST' })).status, 200)
})

afterEach(async () => {
  app.closeAllConnections()
  app.close()
  await tunnel.close()
})

test("the operator's answer comes through the tunnel", async () => {
  const answer = await fetch(`${base}/info`)
  assert.equal(answer.status, 200)
  assert.equal(answer.headers.get('x-operator'), 'yes')
  assert.equal(await answer.text(), 'ok')
})

test("a raw 404 through the tunnel is answered with the public gateway's body", async () => {
  const answer = await fetch(`${base}${RAW}`)
  assert.equal(answer.status, 200)
  assert.equal(answer.headers.get('x-operator'), null)
  assert.equal(await answer.text(), 'settled')
})

test('a request the operator never answers gets 502 and a new session opens for the next one', async () => {
  const answer = await fetch(`${base}/held`)
  assert.equal(answer.status, 502)
  assert.equal(await answer.text(), 'Gateway Hyper tunnel timeout')
  assert.equal(sessions, 2)
  assert.equal((await fetch(`${base}/info`, { method: 'POST' })).status, 200)
})

test('a timeout ends only its own request', async () => {
  const read = fetch(`${base}/held-read`)
  await until(() => release.length === 1)
  const upload = fetch(`${base}/held-upload`, { method: 'POST' })
  await until(() => release.length === 2)
  assert.equal((await read).status, 502)
  // The operator hears that the read was given up.
  await until(() => abandoned.includes('/held-read'))
  assert.equal(sessions, 2)
  assert.equal((await fetch(`${base}/info`, { method: 'POST' })).status, 200)
  assert.equal(closed, 0)
  release[1]()
  const answer = await upload
  assert.equal(answer.status, 200)
  assert.equal(await answer.text(), 'released')
  // The old session goes once nothing is left on it.
  await until(() => closed === 1)
})

test('a timeout behind an older request opens a new session too', async () => {
  const upload = fetch(`${base}/held-upload`, { method: 'POST' })
  await until(() => release.length === 1)
  assert.equal((await fetch(`${base}/held-read`)).status, 502)
  assert.equal(sessions, 2)
  release[0]()
  assert.equal(await (await upload).text(), 'released')
})

test('requests that time out together open one new session', async () => {
  const reads = ['a', 'b', 'c', 'd', 'e', 'f'].map((name) => fetch(`${base}/held-${name}`))
  for (const answer of await Promise.all(reads)) assert.equal(answer.status, 502)
  assert.equal(sessions, 2)
  await until(() => closed === 1)
  assert.equal((await fetch(`${base}/info`, { method: 'POST' })).status, 200)
})

test('reads work again after the operator goes away and comes back', async () => {
  await operator.close()
  assert.equal((await fetch(`${base}/info`)).status, 502)
  operator = await startOperator()
  // At most the reads already waiting on the old operator fail.
  const statuses = []
  for (let i = 0; i < 5 && statuses.at(-1) !== 200; i += 1) {
    statuses.push((await fetch(`${base}/info`)).status)
  }
  assert.equal(statuses.at(-1), 200, `answers: ${statuses}`)
})

test('a client that leaves does not end the other requests on the session', async () => {
  const leaving = new AbortController()
  const left = fetch(`${base}/held-left`, { signal: leaving.signal }).catch(() => 'left')
  await until(() => arrived.includes('/held-left'))
  const upload = fetch(`${base}/held-upload`, { method: 'POST' })
  await until(() => arrived.includes('/held-upload'))
  leaving.abort()
  assert.equal(await left, 'left')
  await new Promise((resolve) => setTimeout(resolve, TIMEOUT_MS * 1.5))
  assert.equal(sessions, 1)
  release[1]()
  const answer = await upload
  assert.equal(answer.status, 200)
  assert.equal(await answer.text(), 'released')
  assert.equal((await fetch(`${base}/held-next`)).status, 502)
  assert.equal(sessions, 2)
})
