import assert from 'node:assert/strict'
import { createServer, request } from 'node:http'
import { once } from 'node:events'
import { after, before, test } from 'node:test'
import { readJsonBody } from '../src/http-util.js'

// feed-ingest tests the helper for every sidecar: scripts/check-http-util keeps the copies identical.
const LIMIT = 20

let server
before(async () => {
  server = createServer(async (req, res) => {
    try {
      const body = await readJsonBody(req, LIMIT)
      res.end(JSON.stringify(body))
    } catch (err) {
      res.statusCode = err.statusCode ?? 400
      res.end(err.message)
    }
  }).listen(0, '127.0.0.1')
  await once(server, 'listening')
})
after(() => server.close())

/** Sends the chunks with no Content-Length unless one is given. */
async function post(chunks, headers = {}) {
  const req = request({ port: server.address().port, host: '127.0.0.1', method: 'POST', headers })
  for (const chunk of chunks) req.write(chunk)
  req.end()
  const [res] = await once(req, 'response')
  let text = ''
  for await (const chunk of res) text += chunk
  return { status: res.statusCode, text }
}

const exact = JSON.stringify({ a: 'x'.repeat(LIMIT - 8) })

test('a body at the limit is read, with or without a Content-Length', async () => {
  assert.equal(Buffer.byteLength(exact), LIMIT)
  assert.deepEqual(await post([exact]), { status: 200, text: exact })
  assert.deepEqual(await post([exact], { 'Content-Length': LIMIT }), { status: 200, text: exact })
})

test('an empty body reads as {}', async () => {
  assert.deepEqual(await post([]), { status: 200, text: '{}' })
})

test('a streamed body past the limit is a 413', async () => {
  const { status } = await post([exact, ' '])
  assert.equal(status, 413)
})

test('the limit counts bytes, not characters', async () => {
  const body = JSON.stringify({ a: 'é'.repeat(LIMIT - 8) })
  assert.equal(body.length, LIMIT)
  assert.equal((await post([body])).status, 413)
})

test('a client that sends a whole large body still gets the 413', async () => {
  const chunk = 'x'.repeat(1024 * 1024)
  const chunks = Array(8).fill(chunk)
  assert.equal((await post(chunks)).status, 413)
  assert.equal((await post(chunks, { 'Content-Length': 8 * chunk.length })).status, 413)
})

test('a body that is not JSON rejects without a status of its own', async () => {
  assert.equal((await post(['{nope'])).status, 400)
})
