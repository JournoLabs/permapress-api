import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { connect } from 'node:net'
import { gzipSync } from 'node:zlib'
import { MOUNT, serve, startProxy } from './proxyProcess.js'

// The proxy as a process, with loopback servers for the operator and the public gateway.
const PUBLISH_KEY = 'made-up-publish-key'
const READER_SECRET = 'made-up-reader-secret'
const ORIGIN = 'https://app.example.com'
const id = (letter) => letter.repeat(43)
const SETTLED = id('a')
const NOWHERE = id('b')
const HELD = id('c')
const GZIPPED = id('d')
const UNREACHABLE = id('e')

// An item's bytes never change, so a browser may keep them for good.
const KEPT = 'public, max-age=31536000, immutable'

const operatorSaw = []
const publicSaw = []
let operator
let publicGateway
let proxy

before(async () => {
  operator = await serve((req, res) => {
    const seen = { method: req.method, url: req.url, headers: req.headers, body: '' }
    operatorSaw.push(seen)
    req.on('data', (chunk) => {
      seen.body += chunk
    })
    req.on('end', () => {
      if (req.url === '/never') return
      if (req.url === '/api/upload/refused') {
        res.writeHead(401, { 'Content-Type': 'text/plain' })
        res.end('unknown key')
      } else if (req.url === '/api/upload/cut') {
        req.socket.destroy()
      } else if (req.url === `/raw/${HELD}`) {
        res.writeHead(200, {
          'Content-Type': 'text/plain',
          'Cache-Control': 'no-cache',
          Vary: 'Accept-Encoding',
        })
        res.end('from the operator')
      } else if (req.url.startsWith('/raw/')) {
        res.writeHead(404, { 'Content-Type': 'application/json', 'X-Operator': 'yes' })
        res.write('{"error":')
        res.end('"not held"}')
      } else {
        res.writeHead(200, { 'Content-Type': 'application/json', 'X-Operator': 'yes' })
        res.end('{"ok":true}')
      }
    })
  })
  publicGateway = await serve((req, res) => {
    publicSaw.push({ url: req.url, headers: req.headers })
    if (req.url === `/raw/${SETTLED}`) {
      res.writeHead(200, {
        'Content-Type': 'text/html',
        ETag: '"settled"',
        'Cache-Control': 'public, max-age=60',
        'Access-Control-Allow-Origin': '*',
        'X-Public': 'yes',
      })
      res.end('<p>settled</p>')
    } else if (req.url === `/raw/${GZIPPED}`) {
      res.writeHead(200, { 'Content-Type': 'text/html', 'Content-Encoding': 'gzip' })
      res.end(gzipSync('<p>zipped</p>'))
    } else if (req.url === `/raw/${UNREACHABLE}`) {
      req.socket.destroy()
    } else {
      res.writeHead(404)
      res.end('public miss')
    }
  })
  proxy = await startProxy({
    SEED_GATEWAY_LOCAL_UPSTREAM: operator.url,
    SEED_GATEWAY_PUBLIC_RAW_BASE: publicGateway.url,
    SEED_GATEWAY_CORS_ORIGINS: `${ORIGIN}, https://other.example.com`,
    SEED_PUBLISH_API_KEY: PUBLISH_KEY,
    READER_GATEWAY_SECRET: READER_SECRET,
  })
})

after(() => {
  proxy?.stop()
  operator?.close()
  publicGateway?.close()
})

test("an answer goes back with the operator's status, headers and body", async () => {
  const answer = await fetch(`${proxy.base}/info?full=1`)
  assert.equal(answer.status, 200)
  assert.equal(answer.headers.get('x-operator'), 'yes')
  assert.equal(await answer.text(), '{"ok":true}')
  assert.equal(operatorSaw.at(-1).url, '/info?full=1')
})

test('a raw item the operator holds is not read from the public gateway', async () => {
  const answer = await fetch(`${proxy.base}/raw/${HELD}`)
  assert.equal(await answer.text(), 'from the operator')
  assert.equal(answer.headers.get('x-seed-gateway-fallback'), null)
  assert.ok(!publicSaw.some(({ url }) => url.includes(HELD)))
})

test("a raw 404 is answered with the public gateway's body", async () => {
  const answer = await fetch(`${proxy.base}/raw/${SETTLED}?v=1`, { headers: { Origin: ORIGIN } })
  assert.equal(answer.status, 200)
  assert.equal(await answer.text(), '<p>settled</p>')
  assert.equal(answer.headers.get('content-type'), 'text/html')
  assert.equal(answer.headers.get('content-length'), '14')
  assert.equal(answer.headers.get('etag'), '"settled"')
  assert.equal(answer.headers.get('cache-control'), KEPT)
  assert.equal(answer.headers.get('x-seed-gateway-fallback'), new URL(publicGateway.url).host)
  // Our CORS headers, none of the public gateway's, and nothing of the operator's 404.
  assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
  assert.equal(answer.headers.get('x-public'), null)
  assert.equal(answer.headers.get('x-operator'), null)
})

test('a gzipped public body goes out decoded, with its own length', async () => {
  const answer = await fetch(`${proxy.base}/raw/${GZIPPED}`)
  assert.equal(await answer.text(), '<p>zipped</p>')
  assert.equal(answer.headers.get('content-encoding'), null)
  assert.equal(answer.headers.get('content-length'), '13')
})

for (const [name, item] of [
  ['has nothing', NOWHERE],
  ["can't be reached", UNREACHABLE],
]) {
  test(`the operator's 404 goes out when the public gateway ${name}`, async () => {
    const answer = await fetch(`${proxy.base}/raw/${item}`)
    assert.equal(answer.status, 404)
    assert.equal(answer.headers.get('content-type'), 'application/json')
    assert.equal(answer.headers.get('x-operator'), 'yes')
    assert.equal(answer.headers.get('x-seed-gateway-fallback'), null)
    assert.equal(await answer.text(), '{"error":"not held"}')
    assert.ok(publicSaw.some(({ url }) => url === `/raw/${item}`))
  })
}

test('a browser keeps a raw item, and nothing else', async () => {
  const kept = async (path, init) =>
    (await fetch(`${proxy.base}${path}`, init)).headers.get('cache-control')
  assert.equal(await kept(`/raw/${HELD}`), KEPT)
  assert.equal(await kept(`/raw/${GZIPPED}`), KEPT)
  assert.equal(await kept(`/raw/${NOWHERE}`), null)
  assert.equal(await kept('/info'), null)
  assert.equal(await kept('/graphql', { method: 'POST', body: '{}' }), null)
})

test('a kept item names the origin it was answered for, asked with one or not', async () => {
  // An <img> sends no Origin. Without Vary its kept copy would answer a later fetch() from the app,
  // which the browser then refuses for want of CORS headers.
  for (const headers of [{}, { Origin: ORIGIN }]) {
    const answer = await fetch(`${proxy.base}/raw/${HELD}`, { headers })
    assert.equal(answer.headers.get('vary'), 'Origin, Accept-Encoding')
    assert.equal((await fetch(`${proxy.base}/raw/${SETTLED}`, { headers })).headers.get('vary'), 'Origin')
  }
})

test('only a GET of one raw item falls back', async () => {
  const seen = publicSaw.length
  assert.equal((await fetch(`${proxy.base}/raw/${SETTLED}`, { method: 'HEAD' })).status, 404)
  assert.equal((await fetch(`${proxy.base}/raw/short`)).status, 404)
  assert.equal(publicSaw.length, seen)
})

test('a request the operator never answers gets 502 at the timeout, and the next one works', async () => {
  const started = Date.now()
  const answer = await fetch(`${proxy.base}/never`, { headers: { Origin: ORIGIN } })
  assert.equal(answer.status, 502)
  assert.equal(await answer.text(), 'Gateway Hyper tunnel timeout')
  assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
  assert.ok(Date.now() - started >= 7900)
  await proxy.until(() => proxy.linesFor('/never').length > 0)
  assert.equal((await fetch(`${proxy.base}/info`)).status, 200)
  // One line: the request the timeout cut isn't logged again as a failed connection.
  assert.deepEqual(proxy.linesFor('/never'), [
    `[seed-gateway-proxy] timeout after 8000 ms: GET ${MOUNT}/never`,
  ])
})

test('uploads carry the publish key upstream, whatever the client sent', async () => {
  const answer = await fetch(`${proxy.base}/api/upload/tx`, {
    method: 'POST',
    headers: { 'X-Seed-Publish-Authorization': 'from the client' },
    body: 'a data item',
  })
  assert.equal(answer.status, 200)
  const seen = operatorSaw.at(-1)
  assert.equal(seen.url, '/api/upload/tx')
  assert.equal(seen.body, 'a data item')
  assert.equal(seen.headers['x-seed-publish-authorization'], PUBLISH_KEY)
  await proxy.until(() => proxy.linesFor('/api/upload/tx').length > 0)
  assert.match(proxy.linesFor('/api/upload/tx')[0], /POST \S+: 200 in \d+ ms$/)
})

test('no other request carries the key', async () => {
  await fetch(`${proxy.base}/info`)
  assert.equal(operatorSaw.at(-1).headers['x-seed-publish-authorization'], undefined)
  await fetch(`${proxy.base}/graphql`, { method: 'POST', body: '{}' })
  assert.equal(operatorSaw.at(-1).url, '/graphql')
  assert.equal(operatorSaw.at(-1).headers['x-seed-publish-authorization'], undefined)
  await fetch(`${proxy.base}/raw/${NOWHERE}`)
  assert.ok(publicSaw.every(({ headers }) => !JSON.stringify(headers).includes(PUBLISH_KEY)))
})

test('the key is in no answer and no log line, for uploads that work and that fail', async () => {
  for (const [path, status] of [
    ['/api/upload/tx', 200],
    ['/api/upload/refused', 401],
    ['/api/upload/cut', 502],
  ]) {
    const seen = proxy.linesFor(path).length
    const answer = await fetch(`${proxy.base}${path}`, { method: 'POST', body: 'x' })
    assert.equal(answer.status, status)
    const sent = JSON.stringify([...answer.headers]) + (await answer.text())
    assert.ok(!sent.includes(PUBLISH_KEY))
    await proxy.until(() => proxy.linesFor(path).length > seen)
  }
  assert.ok(!proxy.log.includes(PUBLISH_KEY))
})

test('CORS: an allowed origin is named back', async () => {
  const preflight = await fetch(`${proxy.base}/info`, {
    method: 'OPTIONS',
    headers: { Origin: ORIGIN },
  })
  assert.equal(preflight.status, 204)
  assert.equal(preflight.headers.get('access-control-allow-origin'), ORIGIN)
  assert.equal(
    preflight.headers.get('access-control-allow-methods'),
    'GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS',
  )
  assert.equal(
    preflight.headers.get('access-control-allow-headers'),
    'Content-Type, Accept, Authorization, X-Requested-With, X-Seed-Publish-Authorization',
  )
  assert.equal(preflight.headers.get('access-control-max-age'), '86400')
  assert.equal(preflight.headers.get('vary'), 'Origin')
  const answer = await fetch(`${proxy.base}/info`, { headers: { Origin: ORIGIN } })
  assert.equal(answer.headers.get('access-control-allow-origin'), ORIGIN)
})

test('CORS: a refused origin gets 403 to its preflight and no CORS headers on a read', async () => {
  const headers = { Origin: 'https://elsewhere.example.com' }
  const preflight = await fetch(`${proxy.base}/info`, { method: 'OPTIONS', headers })
  assert.equal(preflight.status, 403)
  assert.equal(await preflight.text(), 'CORS origin not allowed')
  assert.equal(preflight.headers.get('access-control-allow-origin'), null)
  const answer = await fetch(`${proxy.base}/info`, { headers })
  assert.equal(answer.status, 200)
  assert.equal(answer.headers.get('access-control-allow-origin'), null)
})

test('health answers without the operator, and a path outside the mount is a 404', async () => {
  const seen = operatorSaw.length
  assert.deepEqual(await (await fetch(`${proxy.origin}/health`)).json(), {
    ok: true,
    mountPath: MOUNT,
    mode: 'local-upstream',
  })
  const outside = await fetch(`${proxy.origin}/info`)
  assert.equal(outside.status, 404)
  assert.equal(await outside.text(), `Not found. Mount Path B traffic at ${MOUNT}`)
  assert.equal(operatorSaw.length, seen)
})

test('without a key or with any origin allowed, uploads and CORS pass through', async () => {
  const open = await startProxy({
    SEED_GATEWAY_LOCAL_UPSTREAM: operator.url,
    SEED_GATEWAY_CORS_ORIGINS: '*',
  })
  try {
    const answer = await fetch(`${open.base}/api/upload/tx`, {
      method: 'POST',
      headers: {
        Origin: 'https://elsewhere.example.com',
        'X-Seed-Publish-Authorization': 'from the client',
      },
      body: 'x',
    })
    assert.equal(answer.headers.get('access-control-allow-origin'), '*')
    assert.equal(answer.headers.get('vary'), null)
    assert.equal(operatorSaw.at(-1).headers['x-seed-publish-authorization'], 'from the client')
    // `off` leaves the operator's 404 alone.
    const seen = publicSaw.length
    assert.equal((await fetch(`${open.base}/raw/${SETTLED}`)).status, 404)
    assert.equal(publicSaw.length, seen)
    assert.match(open.log, /SEED_PUBLISH_API_KEY is unset/)
  } finally {
    open.stop()
  }
})

// The Reader's own path (permapress 0356).
const readerUrl = (path, base = proxy.base) => `${new URL(base).origin}/api/reader-gateway${path}`
const asReader = { Authorization: `Bearer ${READER_SECRET}` }

test('the Reader reads on its own path what the public one serves', async () => {
  const [ours, theirs] = await Promise.all([
    fetch(readerUrl(`/raw/${HELD}`), { headers: asReader }),
    fetch(`${proxy.base}/raw/${HELD}`),
  ])
  assert.equal(ours.status, 200)
  assert.equal(await ours.text(), await theirs.text())
  assert.equal(ours.headers.get('cache-control'), KEPT)
  assert.equal(operatorSaw.at(-1).url, `/raw/${HELD}`)
})

test("the Reader's path falls back to the public gateway too", async () => {
  const answer = await fetch(readerUrl(`/raw/${SETTLED}?v=1`), { headers: asReader })
  assert.equal(answer.status, 200)
  assert.equal(await answer.text(), '<p>settled</p>')
})

test("the Reader's secret goes to nobody and in no log line", async () => {
  await (await fetch(readerUrl('/info'), { headers: asReader })).text()
  assert.equal(operatorSaw.at(-1).url, '/info')
  await (await fetch(readerUrl(`/raw/${NOWHERE}`), { headers: asReader })).text()
  assert.ok(![...operatorSaw, ...publicSaw].some(({ headers }) => headers.authorization))
  assert.ok(!proxy.log.includes(READER_SECRET))
})

test("the Reader's path is a 401 without its secret, and nothing is read", async () => {
  const before = operatorSaw.length
  for (const Authorization of [undefined, 'Bearer wrong', 'Bearer ', READER_SECRET]) {
    const headers = Authorization === undefined ? {} : { Authorization }
    const answer = await fetch(readerUrl(`/raw/${HELD}`), { headers })
    assert.equal(answer.status, 401, String(Authorization))
    await answer.text()
  }
  assert.equal(operatorSaw.length, before)
})

test("the Reader's path only reads", async () => {
  const before = operatorSaw.length
  for (const [method, path] of [
    ['POST', '/graphql'],
    ['POST', '/api/upload/arweave/batch'],
    ['PUT', `/raw/${HELD}`],
    ['GET', '/api/upload/refused'],
    ['GET', `/raw/${HELD}/..%2finfo`],
    ['GET', ''],
  ]) {
    const answer = await fetch(readerUrl(path), { method, headers: asReader })
    assert.equal(answer.status, 404, `${method} ${path}`)
    await answer.text()
  }
  assert.equal(operatorSaw.length, before)
})

test("with no secret set, nobody gets in on the Reader's path", async () => {
  const plain = await startProxy({ SEED_GATEWAY_LOCAL_UPSTREAM: operator.url })
  try {
    for (const Authorization of ['Bearer ', 'Bearer undefined', `Bearer ${READER_SECRET}`]) {
      const answer = await fetch(readerUrl(`/raw/${HELD}`, plain.base), {
        headers: { Authorization },
      })
      assert.equal(answer.status, 401, Authorization)
      await answer.text()
    }
  } finally {
    plain.stop()
  }
})

test("a redirect to the public path doesn't take the Reader's secret to the operator", async () => {
  // `fetch` keeps the header when a redirect stays on the host.
  await (await fetch(`${proxy.base}/info`, { headers: asReader })).text()
  assert.equal(operatorSaw.at(-1).headers.authorization, undefined)
})

/** Everything the proxy answers to `text`, sent as it is. */
function sendRaw(text) {
  return new Promise((resolve, reject) => {
    const socket = connect(Number(new URL(proxy.base).port), '127.0.0.1', () => socket.write(text))
    let answer = ''
    socket.on('data', (chunk) => {
      answer += chunk
    })
    socket.on('end', () => resolve(answer))
    socket.on('error', reject)
  })
}

for (const [name, path, authorization] of [
  ['the public path', `${MOUNT}/raw/${HELD}`, ''],
  ["the Reader's path", `/api/reader-gateway/raw/${HELD}`, `Authorization: Bearer ${READER_SECRET}\r\n`],
]) {
  test(`a read with a body is refused on ${name}, so it can't carry a second request`, async () => {
    const smuggled = 'POST /api/upload/smuggled HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n'
    const chunked = `${smuggled.length.toString(16)}\r\n${smuggled}\r\n0\r\n\r\n`
    const before = operatorSaw.length
    for (const method of ['GET', 'HEAD']) {
      for (const [framing, body] of [
        [`Content-Length: ${smuggled.length}`, smuggled],
        ['Transfer-Encoding: chunked', chunked],
      ]) {
        const answer = await sendRaw(
          `${method} ${path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n${authorization}${framing}\r\n\r\n${body}`,
        )
        assert.match(answer, /^HTTP\/1\.1 400 /, `${method} ${framing}`)
      }
    }
    assert.equal(operatorSaw.length, before)
  })
}
