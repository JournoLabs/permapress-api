import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'

// The proxy runs as it does in the container, against an upstream on loopback instead of the tunnel.
const ANSWERS = {
  '/info': [200, '{"release":"1"}'],
  '/missing': [404, 'no such item'],
  '/refused': [403, 'client key\nnot allowed'],
  '/down': [502, 'x'.repeat(5000)],
}

let upstream
let proxy
let base
let log = ''

async function freePort() {
  const server = createServer().listen(0, '127.0.0.1')
  await once(server, 'listening')
  const { port } = server.address()
  server.close()
  await once(server, 'close')
  return port
}

async function until(check) {
  const deadline = Date.now() + 5000
  while (!check()) {
    assert.ok(Date.now() < deadline, `timed out; the proxy logged:\n${log}`)
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
}

const linesFor = (path) => log.split('\n').filter((line) => line.includes(`/api/seed-gateway${path}`))

before(async () => {
  upstream = createServer((req, res) => {
    if (req.url === '/cut') {
      req.socket.destroy()
      return
    }
    const [status, body] = ANSWERS[req.url]
    res.writeHead(status, { 'Content-Type': 'text/plain' })
    res.end(body)
  }).listen(0, '127.0.0.1')
  await once(upstream, 'listening')
  const port = await freePort()
  base = `http://127.0.0.1:${port}/api/seed-gateway`
  proxy = spawn(process.execPath, [fileURLToPath(new URL('../src/index.js', import.meta.url))], {
    env: {
      PATH: process.env.PATH,
      SEED_GATEWAY_LOCAL_UPSTREAM: `http://127.0.0.1:${upstream.address().port}`,
      SEED_GATEWAY_PROXY_HOST: '127.0.0.1',
      SEED_GATEWAY_PROXY_PORT: String(port),
      SEED_GATEWAY_PUBLIC_RAW_BASE: 'off',
    },
  })
  for (const stream of [proxy.stdout, proxy.stderr]) {
    stream.on('data', (chunk) => {
      log += chunk
    })
  }
  await until(() => log.includes('listening at'))
})

after(() => {
  proxy?.kill()
  upstream?.close()
})

test('an error answer is logged on one line with its status and the start of its body', async () => {
  const answer = await fetch(`${base}/refused`)
  assert.equal(answer.status, 403)
  assert.equal(await answer.text(), 'client key\nnot allowed')
  await until(() => linesFor('/refused').length > 0)
  assert.match(
    linesFor('/refused')[0],
    /^\[seed-gateway-proxy\] GET \/api\/seed-gateway\/refused: 403 in \d+ ms: client key not allowed$/,
  )
})

test('a long error body is cut in the log and sent whole', async () => {
  const answer = await fetch(`${base}/down`)
  assert.equal((await answer.text()).length, 5000)
  await until(() => linesFor('/down').length > 0)
  assert.equal(linesFor('/down').length, 1)
  assert.ok(linesFor('/down')[0].length < 400)
})

test('a failed connection to the gateway is logged with its reason', async () => {
  const answer = await fetch(`${base}/cut`)
  assert.equal(answer.status, 502)
  await until(() => linesFor('/cut').length > 0)
  assert.match(linesFor('/cut')[0], /: 502 in \d+ ms: Gateway local upstream error: /)
})

test('a success and a 404 are not logged', async () => {
  await (await fetch(`${base}/info`)).text()
  assert.equal((await fetch(`${base}/missing`)).status, 404)
  // A logged request after them shows the log is caught up.
  const seen = linesFor('/refused').length
  await (await fetch(`${base}/refused`)).text()
  await until(() => linesFor('/refused').length > seen)
  assert.deepEqual(linesFor('/info'), [])
  assert.deepEqual(linesFor('/missing'), [])
})
