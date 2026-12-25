import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer, request } from 'node:http'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'

const MIB = 1024 * 1024

let child
let port

before(async () => {
  const probe = createServer().listen(0, '127.0.0.1')
  await once(probe, 'listening')
  port = probe.address().port
  probe.close()
  await once(probe, 'close')
  child = spawn(process.execPath, ['--import', '@seedprotocol/sdk/node-eas-lodash', 'src/index.js'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: {
      ...process.env,
      FEED_PUBLISH_HOST: '127.0.0.1',
      FEED_PUBLISH_PORT: String(port),
      THIRDWEB_CLIENT_ID: 'test',
      THIRDWEB_SECRET_KEY: 'test',
    },
    stdio: ['ignore', 'pipe', 'inherit'],
  })
  await once(child.stdout, 'data')
})
after(() => child.kill())

/** Declares a length without sending the body, which is enough for the early refusal. */
async function declare(length) {
  const req = request({
    host: '127.0.0.1',
    port,
    method: 'POST',
    path: '/publish',
    headers: { 'Content-Length': length },
  })
  req.on('error', () => {})
  req.flushHeaders()
  const [res] = await once(req, 'response', { signal: AbortSignal.timeout(20_000) })
  let text = ''
  for await (const chunk of res) text += chunk
  req.destroy()
  return { status: res.statusCode, body: JSON.parse(text) }
}

const post = (path, body) => fetch(`http://127.0.0.1:${port}${path}`, { method: 'POST', body })

test('a request past 160 MiB is a 413 that says so', async () => {
  assert.deepEqual(await declare(160 * MIB + 1), {
    status: 413,
    body: { error: 'The request is larger than 160 MiB' },
  })
})

test('a 134 MiB body, 100 MiB of files as base64, gets past the limit', async () => {
  // Another chain's id, so the answer is that check's 409 and nothing is published.
  const file = 'a'.repeat(134 * MIB)
  const res = await post('/publish', JSON.stringify({ chainId: 1, propertyBag: { file } }))
  assert.equal(res.status, 409)
})

test('invalid JSON is still a 400', async () => {
  const res = await post('/publish', '{nope')
  assert.equal(res.status, 400)
  assert.deepEqual(await res.json(), { error: 'Invalid JSON' })
})
