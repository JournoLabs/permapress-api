import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { serve, startProxy } from './proxyProcess.js'

// The proxy runs as it does in the container, against an upstream on loopback instead of the tunnel.
const ANSWERS = {
  '/info': [200, '{"release":"1"}'],
  '/missing': [404, 'no such item'],
  '/refused': [403, 'client key\nnot allowed'],
  '/down': [502, 'x'.repeat(5000)],
}

let upstream
let proxy

before(async () => {
  upstream = await serve((req, res) => {
    if (req.url === '/cut') {
      req.socket.destroy()
      return
    }
    const [status, body] = ANSWERS[req.url]
    res.writeHead(status, { 'Content-Type': 'text/plain' })
    res.end(body)
  })
  proxy = await startProxy({ SEED_GATEWAY_LOCAL_UPSTREAM: upstream.url })
})

after(() => {
  proxy?.stop()
  upstream?.close()
})

test('an error answer is logged on one line with its status and the start of its body', async () => {
  const answer = await fetch(`${proxy.base}/refused`)
  assert.equal(answer.status, 403)
  assert.equal(await answer.text(), 'client key\nnot allowed')
  await proxy.until(() => proxy.linesFor('/refused').length > 0)
  assert.match(
    proxy.linesFor('/refused')[0],
    /^\[seed-gateway-proxy\] GET \/api\/seed-gateway\/refused: 403 in \d+ ms: client key not allowed$/,
  )
})

test('a long error body is cut in the log and sent whole', async () => {
  const answer = await fetch(`${proxy.base}/down`)
  assert.equal((await answer.text()).length, 5000)
  await proxy.until(() => proxy.linesFor('/down').length > 0)
  assert.equal(proxy.linesFor('/down').length, 1)
  assert.ok(proxy.linesFor('/down')[0].length < 400)
})

test('a failed connection to the gateway is logged with its reason', async () => {
  const answer = await fetch(`${proxy.base}/cut`)
  assert.equal(answer.status, 502)
  await proxy.until(() => proxy.linesFor('/cut').length > 0)
  assert.match(proxy.linesFor('/cut')[0], /: 502 in \d+ ms: Gateway local upstream error: /)
})

test('a success and a 404 are not logged', async () => {
  await (await fetch(`${proxy.base}/info`)).text()
  assert.equal((await fetch(`${proxy.base}/missing`)).status, 404)
  // A logged request after them shows the log is caught up.
  const seen = proxy.linesFor('/refused').length
  await (await fetch(`${proxy.base}/refused`)).text()
  await proxy.until(() => proxy.linesFor('/refused').length > seen)
  assert.deepEqual(proxy.linesFor('/info'), [])
  assert.deepEqual(proxy.linesFor('/missing'), [])
})

test('an idle connection stays open longer than a publish can last', async () => {
  const res = await fetch(new URL('/health', proxy.base)) // `/info` would show the upstream’s header
  await res.text()
  assert.equal(res.headers.get('keep-alive'), 'timeout=300')
})
