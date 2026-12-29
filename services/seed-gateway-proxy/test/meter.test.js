import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { once } from 'node:events'
import { request } from 'node:http'
import { after, afterEach, before, beforeEach, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createApp } from '../src/app.js'
import { createLocalUpstream } from '../src/localUpstream.js'
import { createMeter } from '../src/meter.js'
import { MOUNT, freePort, serve, startProxy } from './proxyProcess.js'

const PUBLISH_KEY = 'made-up-publish-key'
const SECRET = 'made-up-meter-secret'
const ORIGIN = 'https://app.example.com'
const PASS = 'made-up-pass'
const UPLOAD = '/api/upload/arweave/batch'
const MAX_BYTES = 105_906_176

let operatorSaw
let djangoSaw
// What Django and the operator do next; `null` never answers.
let reserveAnswer
let operatorStatus
let operator
let django
let app
let base

async function body(req) {
  let text = ''
  for await (const chunk of req) text += chunk
  return text
}

const until = async (check) => {
  const deadline = Date.now() + 5000
  while (!check()) {
    assert.ok(Date.now() < deadline, 'timed out')
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
}
const pause = () => new Promise((resolve) => setTimeout(resolve, 150))
const reserves = () => djangoSaw.filter(({ url }) => url.endsWith('/reserve'))
const settles = () => djangoSaw.filter(({ url }) => url.endsWith('/settle'))

before(async () => {
  operator = await serve(async (req, res) => {
    const seen = { url: req.url, headers: req.headers }
    operatorSaw.push(seen)
    seen.body = await body(req).catch(() => undefined)
    if (operatorStatus === null) return
    if (operatorStatus === 'cut') return req.socket.destroy()
    res.writeHead(operatorStatus, { 'Content-Type': 'application/json' })
    res.end('{"ok":true}')
  })
  django = await serve(async (req, res) => {
    const sent = await body(req)
    djangoSaw.push({ url: req.url, headers: req.headers, body: JSON.parse(sent) })
    if (req.url.endsWith('/settle')) {
      res.writeHead(204).end()
    } else if (reserveAnswer !== null) {
      res.writeHead(reserveAnswer.code ?? 200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify(reserveAnswer))
    }
  })
  app = createApp({
    upstream: createLocalUpstream(operator.url),
    corsOrigins: [ORIGIN],
    publishKey: PUBLISH_KEY,
    uploadTimeoutMs: 400,
    meter: createMeter({
      url: `${django.url}/internal/uploads`,
      secret: SECRET,
      host: 'api.example.com',
      timeoutMs: 300,
    }),
  }).listen(0, '127.0.0.1')
  await once(app, 'listening')
  base = `http://127.0.0.1:${app.address().port}${MOUNT}`
})

after(() => {
  app.closeAllConnections()
  app.close()
  operator.close()
  django.close()
})

beforeEach(() => {
  operatorSaw = []
  djangoSaw = []
  reserveAnswer = { allow: true, chargeId: 'c1' }
  operatorStatus = 200
})
afterEach(pause)

const upload = (sent = 'four', headers = {}) =>
  fetch(`${base}${UPLOAD}`, {
    method: 'POST',
    headers: { Origin: ORIGIN, 'X-Seed-Publish-Authorization': PASS, ...headers },
    body: sent,
  })

/** An upload whose response and connection the test controls. */
function rawUpload(headers) {
  const req = request(`${base}${UPLOAD}`, { method: 'POST', headers })
  const answer = new Promise((resolve) => req.on('response', resolve))
  req.on('error', () => {})
  return { req, answer }
}

test('an upload is charged, forwarded with our key, then settled as stored', async () => {
  const answer = await upload('four', { 'X-Forwarded-For': '198.51.100.1, 203.0.113.9' })
  assert.equal(answer.status, 200)
  assert.equal(operatorSaw.length, 1)
  assert.equal(operatorSaw[0].body, 'four')
  assert.equal(operatorSaw[0].headers['x-seed-publish-authorization'], PUBLISH_KEY)
  assert.ok(!JSON.stringify(operatorSaw).includes(PASS))
  assert.deepEqual(reserves()[0].body, { pass: PASS, bytes: 4, ip: '203.0.113.9' })
  await until(() => settles().length === 1)
  assert.equal(settles()[0].url, '/internal/uploads/c1/settle')
  assert.deepEqual(settles()[0].body, { stored: true })
  // Production Django refuses an unknown host and redirects plain HTTP.
  for (const { headers } of djangoSaw) {
    assert.equal(headers.host, 'api.example.com')
    assert.equal(headers['x-forwarded-proto'], 'https')
    assert.equal(headers['x-upload-meter-secret'], SECRET)
  }
})

for (const status of [401, 402, 429]) {
  test(`a refusal reaches the app as ${status}, and nothing is forwarded`, async () => {
    reserveAnswer = { allow: false, status }
    const answer = await upload()
    assert.equal(answer.status, status)
    assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
    assert.equal(operatorSaw.length, 0)
    assert.equal(settles().length, 0)
  })
}

test('an upload with no pass is still asked about', async () => {
  reserveAnswer = { allow: false, status: 401 }
  const answer = await fetch(`${base}${UPLOAD}`, { method: 'POST', body: 'x' })
  assert.equal(answer.status, 401)
  assert.equal(reserves()[0].body.pass, '')
})

test('without a charge there is nothing to settle', async () => {
  reserveAnswer = { allow: true, chargeId: null }
  assert.equal((await upload()).status, 200)
  await pause()
  assert.equal(settles().length, 0)
})

test('an upload that does not say its size is 411', async () => {
  const { req, answer } = rawUpload({ 'Transfer-Encoding': 'chunked' })
  req.end('four')
  assert.equal((await answer).statusCode, 411)
  assert.equal(djangoSaw.length + operatorSaw.length, 0)
})

test('an upload past 101 MiB is 413, and one of exactly that is asked about', async () => {
  const over = rawUpload({ 'Content-Length': MAX_BYTES + 1 })
  over.req.flushHeaders()
  assert.equal((await over.answer).statusCode, 413)
  over.req.destroy()
  assert.equal(djangoSaw.length, 0)

  reserveAnswer = { allow: false, status: 402 }
  const exact = rawUpload({ 'Content-Length': MAX_BYTES })
  exact.req.flushHeaders()
  assert.equal((await exact.answer).statusCode, 402)
  exact.req.destroy()
  assert.equal(operatorSaw.length, 0)
})

for (const [name, next] of [
  ['never answers', null],
  ['fails', { code: 500 }],
  ['answers something else', { hello: 'there' }],
]) {
  test(`an upload is 503 when Django ${name}`, async () => {
    reserveAnswer = next
    const answer = await upload()
    assert.equal(answer.status, 503)
    assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
    assert.equal(operatorSaw.length, 0)
  })
}

test('an upload the operator refuses is settled as not stored', async () => {
  operatorStatus = 500
  assert.equal((await upload()).status, 500)
  await until(() => settles().length === 1)
  assert.deepEqual(settles()[0].body, { stored: false })
})

test('a compressed upload is 415: it would be charged for less than is stored', async () => {
  for (const encoding of ['gzip', 'br', 'identity, gzip']) {
    const answer = await upload('four', { 'Content-Encoding': encoding })
    assert.equal(answer.status, 415)
    assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
  }
  assert.equal(djangoSaw.length + operatorSaw.length, 0)
  assert.equal((await upload('four', { 'Content-Encoding': 'identity' })).status, 200)
})

for (const status of ['cut', 502, 504]) {
  test(`an upload keeps its charge when the gateway's answer is lost (${status})`, async () => {
    operatorStatus = status
    assert.equal((await upload()).status, status === 'cut' ? 502 : status)
    assert.equal(operatorSaw[0].body, 'four')
    await pause()
    assert.equal(settles().length, 0)
  })
}

test("the operator refusing our key isn't shown as the author's pass being refused", async () => {
  operatorStatus = 401
  assert.equal((await upload()).status, 502)
  await until(() => settles().length === 1)
  assert.deepEqual(settles()[0].body, { stored: false })
})

test('an upload that times out keeps its charge', async () => {
  operatorStatus = null
  assert.equal((await upload()).status, 502)
  await pause()
  assert.equal(settles().length, 0)
})

test('a client that leaves once its upload is on its way keeps its charge', async () => {
  operatorStatus = null
  const { req } = rawUpload({ 'Content-Length': 4 })
  req.end('four')
  await until(() => operatorSaw.length === 1)
  req.destroy()
  await pause()
  assert.equal(settles().length, 0)
})

test('a client that leaves before its upload is sent gets its charge back', async () => {
  let answerNow
  const slow = await serve(async (req, res) => {
    const sent = JSON.parse(await body(req))
    djangoSaw.push({ url: req.url, headers: req.headers, body: sent })
    if (req.url.endsWith('/settle')) res.writeHead(204).end()
    else answerNow = () => res.end('{"allow":true,"chargeId":"c2"}')
  })
  const patient = createApp({
    upstream: createLocalUpstream(operator.url),
    meter: createMeter({ url: `${slow.url}/internal/uploads`, secret: SECRET, host: 'x' }),
  }).listen(0, '127.0.0.1')
  await once(patient, 'listening')
  try {
    const url = `http://127.0.0.1:${patient.address().port}${MOUNT}${UPLOAD}`
    const req = request(url, { method: 'POST', headers: { 'Content-Length': 4 } })
    req.on('error', () => {})
    req.end('four')
    await until(() => answerNow)
    req.destroy()
    await pause()
    answerNow()
    await until(() => settles().length === 1)
    assert.deepEqual(settles()[0].body, { stored: false })
    assert.equal(operatorSaw.length, 0)
  } finally {
    patient.closeAllConnections()
    patient.close()
    slow.close()
  }
})

test('reads are not charged, and any other path is 404', async () => {
  assert.equal((await fetch(`${base}/info`)).status, 200)
  const refused = await fetch(`${base}/api/upload/tx`, {
    method: 'POST',
    headers: { Origin: ORIGIN },
    body: 'x',
  })
  assert.equal(refused.status, 404)
  assert.equal(refused.headers.get('access-control-allow-origin'), ORIGIN)
  assert.equal(operatorSaw.length, 1)
  assert.equal(djangoSaw.length, 0)
})

test('the internal port forwards uploads uncharged; the public one charges them', async () => {
  const internal = await freePort()
  reserveAnswer = { allow: false, status: 401 }
  const proxy = await startProxy({
    SEED_GATEWAY_LOCAL_UPSTREAM: operator.url,
    SEED_PUBLISH_API_KEY: PUBLISH_KEY,
    SEED_GATEWAY_INTERNAL_PORT: String(internal),
    UPLOAD_METER_URL: `${django.url}/internal/uploads`,
    UPLOAD_METER_HOST: 'api.example.com',
    UPLOAD_METER_SECRET: SECRET,
    NODE_ENV: 'production',
  })
  try {
    const inside = `http://127.0.0.1:${internal}${MOUNT}${UPLOAD}`
    assert.equal((await fetch(inside, { method: 'POST', body: 'x' })).status, 200)
    assert.equal(djangoSaw.length, 0)
    assert.equal(operatorSaw[0].headers['x-seed-publish-authorization'], PUBLISH_KEY)
    const outside = await fetch(`${proxy.base}${UPLOAD}`, { method: 'POST', body: 'x' })
    assert.equal(outside.status, 401)
    assert.equal(operatorSaw.length, 1)
    assert.ok(!proxy.log.includes(SECRET))
  } finally {
    proxy.stop()
  }
})

test('production will not start without the meter; elsewhere it warns', async () => {
  const meter = {
    UPLOAD_METER_URL: 'http://127.0.0.1:9',
    UPLOAD_METER_HOST: 'x',
    UPLOAD_METER_SECRET: SECRET,
  }
  const index = fileURLToPath(new URL('../src/index.js', import.meta.url))
  for (const missing of Object.keys(meter)) {
    const { status, stderr } = spawnSync(process.execPath, [index], {
      timeout: 5000,
      encoding: 'utf8',
      env: {
        PATH: process.env.PATH,
        NODE_ENV: 'production',
        SEED_GATEWAY_LOCAL_UPSTREAM: operator.url,
        SEED_GATEWAY_PROXY_HOST: '127.0.0.1',
        SEED_GATEWAY_PROXY_PORT: '0',
        ...meter,
        [missing]: ' ',
      },
    })
    assert.equal(status, 1)
    assert.match(stderr, new RegExp(missing))
  }
  const proxy = await startProxy({ SEED_GATEWAY_LOCAL_UPSTREAM: operator.url })
  proxy.stop()
  assert.match(proxy.log, /uploads are not charged/)
})
