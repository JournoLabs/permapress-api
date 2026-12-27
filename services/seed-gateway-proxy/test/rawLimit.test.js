import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { once } from 'node:events'
import { after, before, test } from 'node:test'
import { gzipSync } from 'node:zlib'
import { createApp } from '../src/app.js'
import { createLocalUpstream } from '../src/localUpstream.js'
import { MAX_RAW_BYTES } from '../src/rawFallback.js'
import { MOUNT, serve } from './proxyProcess.js'

const LIMIT = 1024 * 1024
const AT_LIMIT = randomBytes(LIMIT)
const path = (letter) => `/raw/${letter.repeat(43)}`
const [EXACT, DECLARED, ENDLESS, ZIPPED, FULL] = ['a', 'b', 'c', 'd', 'e'].map(path)

let operator
let publicGateway
let endlessSent = 0
let endlessClosed
const apps = []

async function start(options) {
  const app = createApp({
    upstream: createLocalUpstream(operator.url),
    publicRawBase: publicGateway.url,
    ...options,
  }).listen(0, '127.0.0.1')
  apps.push(app)
  await once(app, 'listening')
  return `http://127.0.0.1:${app.address().port}${MOUNT}`
}

before(async () => {
  operator = await serve((req, res) => res.writeHead(404, { 'X-Operator': 'yes' }).end('not held'))
  publicGateway = await serve((req, res) => {
    if (req.url === EXACT) res.end(AT_LIMIT)
    else if (req.url === DECLARED) {
      // Only the headers, so a proxy that waits for the body takes the whole timeout.
      res.writeHead(200, { 'Content-Length': String(LIMIT + 1) }).flushHeaders()
    } else if (req.url === ENDLESS) {
      endlessClosed = once(res, 'close')
      const more = () => {
        while (!res.destroyed && endlessSent < LIMIT * 50) {
          endlessSent += 65536
          if (!res.write(Buffer.alloc(65536))) return res.once('drain', more)
        }
        return res.end()
      }
      more()
    } else if (req.url === ZIPPED) {
      res.writeHead(200, { 'Content-Encoding': 'gzip' }).end(gzipSync(Buffer.alloc(LIMIT + 1)))
    } else if (req.url === FULL) {
      res.writeHead(200, { 'Content-Length': String(MAX_RAW_BYTES + 1) }).flushHeaders()
    }
  })
})

after(() => {
  for (const app of apps) {
    app.closeAllConnections()
    app.close()
  }
  operator?.close()
  publicGateway?.close()
})

async function assertOperatorMiss(answer) {
  assert.equal(answer.status, 404)
  assert.equal(answer.headers.get('x-operator'), 'yes')
  assert.equal(answer.headers.get('x-seed-gateway-fallback'), null)
  assert.equal(await answer.text(), 'not held')
}

test('a body at the limit is served whole', async () => {
  const answer = await fetch(`${await start({ maxRawBytes: LIMIT })}${EXACT}`)
  assert.equal(answer.status, 200)
  assert.equal(answer.headers.get('content-length'), String(LIMIT))
  assert.ok(Buffer.from(await answer.arrayBuffer()).equals(AT_LIMIT))
})

test("past the limit the client gets the operator's 404", async () => {
  const base = await start({ maxRawBytes: LIMIT })
  // By its Content-Length, before any of the body.
  const started = Date.now()
  await assertOperatorMiss(await fetch(`${base}${DECLARED}`))
  assert.ok(Date.now() - started < 5000)
  // By count, with no Content-Length, and the rest is never read.
  await assertOperatorMiss(await fetch(`${base}${ENDLESS}`))
  await endlessClosed
  assert.ok(endlessSent < LIMIT * 20, `${endlessSent} bytes sent`)
  // By its decoded size, when the Content-Length is the gzipped one.
  await assertOperatorMiss(await fetch(`${base}${ZIPPED}`))
})

test('the limit is 64 MiB unless set', async () => {
  assert.equal(MAX_RAW_BYTES, 64 * 1024 * 1024)
  await assertOperatorMiss(await fetch(`${await start()}${FULL}`))
})
