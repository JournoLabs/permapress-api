import assert from 'node:assert/strict'
import dns from 'node:dns'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { classifyUrl } from '../src/classifyUrl.js'
import { fetchFile } from '../src/fetchFile.js'

const RESOLVE_UA = 'PermapressFeedResolve/1.0 (+https://permapress.xyz)'

// Two names resolve, both to loopback; only fixture.test is on the allow list.
beforeEach(() => {
  mock.method(dns.promises, 'lookup', async (hostname) => {
    if (['fixture.test', 'private.test'].includes(hostname)) {
      return [{ address: '127.0.0.1', family: 4 }]
    }
    throw Object.assign(new Error(`ENOTFOUND ${hostname}`), { code: 'ENOTFOUND' })
  })
})
afterEach(() => {
  mock.restoreAll()
})

let server
let port
let base
let hits = []
before(async () => {
  server = createServer((req, res) => {
    const { method, url, headers } = req
    hits.push({ method, url, ua: headers['user-agent'], accept: headers.accept, range: headers.range })
    const redirects = {
      '/moved': '/a.mp3',
      '/moved-no-head': '/no-head.mp3',
      '/loop': '/loop',
      '/to-private-address': 'http://10.0.0.1/a.mp3',
      '/to-private-name': `http://private.test:${port}/secret`,
      '/to-file': 'file:///etc/passwd',
    }
    if (url === '/slow') return
    if (url in redirects) res.writeHead(302, { location: redirects[url] })
    else if (url === '/nowhere') res.writeHead(302)
    else if (url === '/no-head.mp3' && method === 'HEAD') res.writeHead(405)
    else if (url.endsWith('.mp3')) res.writeHead(200, { 'content-type': 'audio/mpeg; x=1' })
    else res.writeHead(404, { 'content-type': 'text/plain' })
    res.end(method === 'GET' && url.endsWith('.mp3') ? 'sound' : undefined)
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  port = server.address().port
  base = `http://fixture.test:${port}`
  process.env.FEED_INGEST_ALLOW_HOSTS = 'fixture.test'
})
beforeEach(() => {
  hits = []
})
after(() => {
  delete process.env.FEED_INGEST_ALLOW_HOSTS
  server.closeAllConnections()
  server.close()
})

const unknown = (path, error) => ({
  class: 'unknown',
  contentType: '',
  finalUrl: `${base}${path}`,
  error,
})

test('fetchFile follows a redirect as the resolve agent', async () => {
  const file = await fetchFile(`${base}/moved`)
  assert.equal(file.bytes.toString(), 'sound')
  assert.equal(file.contentType, 'audio/mpeg')
  assert.equal(file.finalUrl, `${base}/a.mp3`)
  const sent = { method: 'GET', ua: RESOLVE_UA, accept: '*/*', range: undefined }
  assert.deepEqual(hits, [
    { ...sent, url: '/moved' },
    { ...sent, url: '/a.mp3' },
  ])
})

test('fetchFile refuses a redirect to a private address or another scheme', async () => {
  for (const path of ['/to-private-address', '/to-private-name', '/to-file']) {
    await assert.rejects(fetchFile(`${base}${path}`), { statusCode: 400 }, path)
  }
  assert.deepEqual(hits.map((h) => h.url), ['/to-private-address', '/to-private-name', '/to-file'])
})

test('fetchFile answers a redirect that leads nowhere, an error status and a timeout', async () => {
  const cases = [
    ['/nowhere', { statusCode: 502, message: 'Redirect without Location' }],
    ['/loop', { statusCode: 502, message: 'Too many redirects' }],
    ['/gone', { statusCode: 502, message: 'Upstream fetch failed (404)', upstreamStatus: 404 }],
    ['/slow', { statusCode: 504, message: 'File fetch timed out' }],
  ]
  for (const [path, want] of cases) {
    await assert.rejects(fetchFile(`${base}${path}`, { timeoutMs: 200 }), want, path)
  }
  assert.equal(hits.filter((h) => h.url === '/loop').length, 8)
})

test('classifyUrl follows a redirect with HEAD as the resolve agent', async () => {
  assert.deepEqual(await classifyUrl(`${base}/moved`), {
    class: 'audio',
    contentType: 'audio/mpeg',
    finalUrl: `${base}/a.mp3`,
  })
  const sent = { method: 'HEAD', ua: RESOLVE_UA, accept: '*/*', range: undefined }
  assert.deepEqual(hits, [
    { ...sent, url: '/moved' },
    { ...sent, url: '/a.mp3' },
  ])
})

test('classifyUrl asks for one byte where the hop refuses HEAD', async () => {
  const got = await classifyUrl(`${base}/moved-no-head`)
  assert.equal(got.class, 'audio')
  assert.deepEqual(
    hits.map(({ method, url, range }) => [method, url, range]),
    [
      ['HEAD', '/moved-no-head', undefined],
      ['HEAD', '/no-head.mp3', undefined],
      ['GET', '/no-head.mp3', 'bytes=0-0'],
    ],
  )
})

test('classifyUrl answers unknown for a redirect to a private address or another scheme', async () => {
  const refused = 'URL host is not allowed'
  assert.deepEqual(
    await classifyUrl(`${base}/to-private-address`),
    unknown('/to-private-address', refused),
  )
  assert.equal((await classifyUrl(`${base}/to-private-name`)).error, refused)
  assert.deepEqual(
    await classifyUrl(`${base}/to-file`),
    unknown('/to-file', 'Only http(s) URLs are allowed'),
  )
  assert.deepEqual(hits.map((h) => h.url), ['/to-private-address', '/to-private-name', '/to-file'])
})

test('classifyUrl answers unknown rather than throwing', async () => {
  // Only the path that never answers gets a short limit: on a busy machine the others can pass it.
  for (const [path, error, opts] of [
    ['/nowhere', 'Redirect without Location'],
    ['/loop', 'Too many redirects'],
    ['/slow', 'URL probe timed out', { timeoutMs: 200 }],
  ]) {
    assert.deepEqual(await classifyUrl(`${base}${path}`, opts), unknown(path, error))
  }
  assert.deepEqual(await classifyUrl(`${base}/gone`), {
    ...unknown('/gone', 'Upstream probe failed (404)'),
    contentType: 'text/plain',
    status: 404,
  })
})

test('classifyUrl refuses a first address that is private by throwing', async () => {
  await assert.rejects(classifyUrl('http://10.0.0.1/'), { statusCode: 400 })
})
