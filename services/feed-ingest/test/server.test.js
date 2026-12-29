import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer, request } from 'node:http'
import { fileURLToPath } from 'node:url'
import { after, before, test } from 'node:test'
import { handle, sidecarMappings } from '../src/index.js'

const MIB = 1024 * 1024

process.env.FEED_INGEST_ALLOW_HOSTS = 'localhost'

let server
let port
let files

async function listen(handler) {
  const listening = createServer(handler).listen(0, '127.0.0.1')
  await once(listening, 'listening')
  return listening
}

/** A port on which nothing listens. */
async function freePort() {
  const probe = await listen()
  const free = probe.address().port
  probe.close()
  await once(probe, 'close')
  return free
}

before(async () => {
  server = await listen(handle)
  port = server.address().port
  files = await listen((req, res) => {
    if (req.url === '/gone') {
      res.writeHead(404, { 'retry-after': '60' })
      res.end()
      return
    }
    res.writeHead(200, { 'content-type': 'image/png' })
    res.end('0123456789')
  })
})
after(() => {
  for (const listening of [server, files]) {
    listening.closeAllConnections()
    listening.close()
  }
})

test('node src/index.js, as the image starts it, listens on FEED_INGEST_PORT', async () => {
  const free = await freePort()
  const child = spawn(process.execPath, ['src/index.js'], {
    cwd: fileURLToPath(new URL('..', import.meta.url)),
    env: { ...process.env, FEED_INGEST_HOST: '127.0.0.1', FEED_INGEST_PORT: String(free) },
    stdio: ['ignore', 'pipe', 'inherit'],
  })
  try {
    await once(child.stdout, 'data', { signal: AbortSignal.timeout(20_000) })
    const res = await fetch(`http://127.0.0.1:${free}/health`)
    assert.deepEqual(await res.json(), { ok: true })
  } finally {
    child.kill()
  }
})

/** Declares a length without sending the body, which is enough for the early refusal. */
async function declare(length) {
  const req = request({
    host: '127.0.0.1',
    port,
    method: 'POST',
    path: '/apply',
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

test('a 40 MiB body, a post with inlined images, gets past the limit', async () => {
  // An unknown path, so only the read is timed: the answer is the route's 404, not a 413.
  const res = await post('/nowhere', JSON.stringify({ body: 'a'.repeat(40 * MIB) }))
  assert.equal(res.status, 404)
})

test('invalid JSON is still a 400', async () => {
  const res = await post('/apply', '{nope')
  assert.equal(res.status, 400)
  assert.deepEqual(await res.json(), { error: 'Invalid JSON' })
})

const fetchFile = (body) => post('/fetch-file', JSON.stringify(body))

test('/fetch-file answers a file over maxBytes with its size and type and no base64', async () => {
  const url = `http://localhost:${files.address().port}/a.png`
  const facts = { contentType: 'image/png', finalUrl: url, byteLength: 10 }
  const whole = { ...facts, base64: Buffer.from('0123456789').toString('base64') }
  assert.deepEqual(await (await fetchFile({ url, maxBytes: 9 })).json(), facts)
  assert.deepEqual(await (await fetchFile({ url, maxBytes: 10 })).json(), whole)
  assert.deepEqual(await (await fetchFile({ url })).json(), whole)
})

test('/fetch-file refuses a maxBytes that is not a positive whole number', async () => {
  for (const maxBytes of [0, -1, 1.5, '9', null]) {
    const res = await fetchFile({ url: 'http://localhost/a.png', maxBytes })
    assert.equal(res.status, 400, String(maxBytes))
    assert.deepEqual(await res.json(), { error: 'maxBytes must be a positive whole number' })
  }
})

const answer = async (path, body) => {
  const res = await post(path, JSON.stringify(body))
  return { status: res.status, body: await res.json() }
}

const URL_ROUTES = [
  '/extract',
  '/page-images',
  '/classify',
  '/fetch-text',
  '/inspect',
  '/fetch-feed',
  '/fetch-file',
]

test('a route that reads a url answers 400 without one', async () => {
  for (const path of URL_ROUTES) {
    for (const body of [{}, { url: '  ' }, { url: 7 }]) {
      assert.deepEqual(await answer(path, body), { status: 400, body: { error: 'Missing url' } }, path)
    }
  }
})

test('a refused address is a 400 with its sentence', async () => {
  for (const path of URL_ROUTES) {
    assert.deepEqual(
      await answer(path, { url: 'http://127.0.0.1/' }),
      { status: 400, body: { error: 'URL host is not allowed' } },
      path,
    )
  }
})

test("each route names the fields of the host's error that its caller reads", async () => {
  const url = `http://localhost:${files.address().port}/gone`
  const failed = { error: 'Upstream fetch failed (404)', upstreamStatus: 404 }
  const read = { status: 404, finalUrl: url, retryAfter: '60' }
  const expected = {
    '/extract': { status: 502, body: { ...failed, finalUrl: url, retryAfter: '60' } },
    '/page-images': { status: 502, body: failed },
    '/fetch-feed': { status: 502, body: failed },
    '/fetch-file': { status: 502, body: failed },
    '/fetch-text': { status: 200, body: { ...read, contentType: null, body: '' } },
    '/inspect': { status: 200, body: { ...read, page: null } },
    '/classify': {
      status: 200,
      body: {
        class: 'unknown',
        contentType: '',
        finalUrl: url,
        status: 404,
        error: 'Upstream probe failed (404)',
      },
    },
  }
  for (const [path, want] of Object.entries(expected)) {
    assert.deepEqual(await answer(path, { url }), want, path)
  }
})

test('a host that cannot be reached is a 502 where Re-publish or a feed reads it, else a 500', async () => {
  const url = `http://localhost:${await freePort()}/`
  const expected = {
    '/extract': 500,
    '/page-images': 500,
    '/fetch-file': 500,
    '/fetch-text': 502,
    '/inspect': 502,
    '/fetch-feed': 502,
  }
  for (const [path, status] of Object.entries(expected)) {
    assert.deepEqual(await answer(path, { url }), { status, body: { error: 'fetch failed' } }, path)
  }
})

test('/parse answers 422 for a body that is not a feed, with or without the site', async () => {
  const bodies = {
    'an HTML page': '<!doctype html><html><head><title>Hi</title></head><body><p>Hi<br></body></html>',
    'well-formed XML that is no feed': '<html><body>Hi</body></html>',
    'broken XML': '<rss><channel><item></rss>',
    'plain text': 'Not found',
  }
  for (const [what, xml] of Object.entries(bodies)) {
    for (const site of [false, true]) {
      const res = await answer('/parse', { xml, site })
      assert.deepEqual(res, { status: 422, body: { error: 'Not a feed' } }, what)
    }
  }
})

test('/parse answers a feed with its items, and 400 for an empty body', async () => {
  const xml =
    '<rss version="2.0"><channel><title>T</title><item><title>A</title></item></channel></rss>'
  const { status, body } = await answer('/parse', { xml })
  assert.equal(status, 200)
  assert.deepEqual(body.items.map((i) => i.title), ['A'])
  assert.deepEqual(await answer('/parse', { xml: ' ' }), {
    status: 400,
    body: { error: 'Missing xml' },
  })
})

test('/apply answers 400 for each missing part', async () => {
  const whole = { rawItem: {}, mappingDocument: {}, targets: [] }
  for (const part of Object.keys(whole)) {
    const res = await answer('/apply', { ...whole, [part]: undefined })
    assert.deepEqual(res, { status: 400, body: { error: `Missing ${part}` } })
  }
})

test('sidecarMappings leaves extract, file and legacy resolve: edges to Django', () => {
  const plain = { sourceId: 'rss-title', propertyName: 'title' }
  const lookup = { sourceId: 'rss-author', propertyName: 'authors', resolve: 'lookup' }
  const mappings = [
    plain,
    { sourceId: 'rss-link', propertyName: 'html', resolve: 'extract' },
    { sourceId: 'rss-enclosure', propertyName: 'featureImage', resolve: 'file' },
    { sourceId: 'resolve:html', propertyName: 'html' },
    lookup,
    { propertyName: 'summary' },
    null,
  ]
  assert.deepEqual(sidecarMappings(mappings), [plain, lookup])
})

test('/apply maps the plain edges and leaves the ones Django applies', async () => {
  const link = 'https://example.com/post'
  const res = await answer('/apply', {
    rawItem: { title: 'A post', link },
    mappingDocument: {
      mappings: [
        { sourceId: 'rss-title', propertyName: 'title' },
        { sourceId: 'rss-link', propertyName: 'html', resolve: 'extract' },
      ],
    },
    targets: [
      { name: 'title', dataType: 'Text' },
      { name: 'html', dataType: 'Text' },
    ],
  })
  assert.deepEqual(res, { status: 200, body: { propertyBag: { title: 'A post' } } })
})
