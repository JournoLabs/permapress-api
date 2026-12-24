import assert from 'node:assert/strict'
import dns from 'node:dns'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { ARCHIVE_UA, fetchText, inspectUrl } from '../src/fetchText.js'

// Only the fixture name resolves, to the local server; nothing reaches real DNS.
beforeEach(() => {
  mock.method(dns.promises, 'lookup', async (hostname) => {
    if (hostname === 'fixture.test') return [{ address: '127.0.0.1', family: 4 }]
    throw Object.assign(new Error(`ENOTFOUND ${hostname}`), { code: 'ENOTFOUND' })
  })
})
afterEach(() => {
  mock.restoreAll()
})

let server
let base
let seenUa
before(async () => {
  server = createServer((req, res) => {
    seenUa = req.headers['user-agent']
    if (req.url === '/busy') {
      res.writeHead(429, { 'retry-after': '7', 'content-type': 'text/plain' })
      res.end('slow down')
    } else if (req.url === '/moved') {
      res.writeHead(301, { location: '/robots.txt' })
      res.end()
    } else if (req.url === '/loop') {
      res.writeHead(302, { location: '/loop' })
      res.end()
    } else if (req.url === '/nowhere') {
      res.writeHead(301)
      res.end()
    } else if (req.url === '/robots.txt') {
      res.writeHead(200, { 'content-type': 'text/plain' })
      res.end('User-agent: *\nDisallow: /private/\n')
    } else if (req.url === '/post') {
      res.writeHead(200, { 'content-type': 'text/html' })
      res.end('<html><head><title>Hi</title><meta property="og:type" content="article"></head><body><article><p>one two three</p></article></body></html>')
    } else {
      res.writeHead(404, { 'content-type': 'text/plain' })
      res.end('nope')
    }
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  base = `http://fixture.test:${server.address().port}`
  process.env.FEED_INGEST_ALLOW_HOSTS = 'fixture.test'
})
after(() => {
  delete process.env.FEED_INGEST_ALLOW_HOSTS
  server.closeAllConnections()
  server.close()
})

test('the archive user agent carries the robots token', () => {
  assert.match(ARCHIVE_UA, /^PermaPressArchive\//)
})

test('fetch-text reports a 429 with its Retry-After and no body', async () => {
  const got = await fetchText(`${base}/busy`)
  assert.equal(got.status, 429)
  assert.equal(got.retryAfter, '7')
  assert.equal(got.body, '')
  assert.equal(seenUa, ARCHIVE_UA)
})

test('fetch-text follows a redirect and names the final URL', async () => {
  const got = await fetchText(`${base}/moved`)
  assert.equal(got.status, 200)
  assert.equal(got.finalUrl, `${base}/robots.txt`)
  assert.match(got.contentType, /text\/plain/)
  assert.match(got.body, /Disallow: \/private\//)
  assert.equal(got.retryAfter, null)
})

test('fetch-text answers a 404 as a status, not an error', async () => {
  const got = await fetchText(`${base}/missing`)
  assert.equal(got.status, 404)
  assert.equal(got.body, '')
})

test('fetch-text answers a redirect loop as the last redirect, not an error', async () => {
  const got = await fetchText(`${base}/loop`)
  assert.deepEqual(got, {
    status: 302,
    finalUrl: `${base}/loop`,
    contentType: null,
    retryAfter: null,
    body: '',
  })
})

test('fetch-text answers a redirect without Location as that redirect', async () => {
  const got = await fetchText(`${base}/nowhere`)
  assert.equal(got.status, 301)
  assert.equal(got.finalUrl, `${base}/nowhere`)
  assert.equal(got.body, '')
})

test('a host that cannot be reached is still an error without a status of its own', async () => {
  await assert.rejects(fetchText('http://gone.test/'), (err) => err.statusCode === undefined)
})

test('fetch-text refuses a private address', async () => {
  await assert.rejects(fetchText('http://10.0.0.1/'), (err) => err.statusCode === 400)
})

test('inspect reads the page, and gives no page for a non-2xx', async () => {
  const ok = await inspectUrl(`${base}/post`)
  assert.equal(ok.status, 200)
  assert.equal(ok.page.title, 'Hi')
  assert.equal(ok.page.isPost, true)
  const gone = await inspectUrl(`${base}/missing`)
  assert.equal(gone.status, 404)
  assert.equal(gone.page, null)
  const loop = await inspectUrl(`${base}/loop`)
  assert.equal(loop.status, 302)
  assert.equal(loop.page, null)
})
