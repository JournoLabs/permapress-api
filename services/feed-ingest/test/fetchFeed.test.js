import assert from 'node:assert/strict'
import dns from 'node:dns'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fetchFeed } from '../src/fetchFeed.js'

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

const RSS = '<rss version="2.0"><channel><title>Café</title></channel></rss>'
let server
let port
let base
let hits = []
before(async () => {
  server = createServer((req, res) => {
    hits.push({ url: req.url, ua: req.headers['user-agent'] })
    if (req.url === '/feed.xml') {
      res.writeHead(200, { 'content-type': 'application/rss+xml' })
      res.end(RSS)
    } else if (req.url === '/latin1.xml') {
      res.writeHead(200, { 'content-type': 'text/xml; charset=ISO-8859-1' })
      res.end(Buffer.from(RSS, 'latin1'))
    } else if (req.url === '/odd.xml') {
      res.writeHead(200, { 'content-type': 'text/xml; charset=nonsense' })
      res.end(RSS)
    } else if (req.url === '/moved') {
      res.writeHead(301, { location: '/feed.xml' })
      res.end()
    } else if (req.url === '/to-metadata') {
      res.writeHead(302, { location: 'http://169.254.169.254/latest/user-data' })
      res.end()
    } else if (req.url === '/to-private-name') {
      res.writeHead(302, { location: `http://private.test:${port}/secret` })
      res.end()
    } else if (req.url === '/slow') {
      // Never answers.
    } else {
      res.writeHead(404)
      res.end('nope')
    }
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

const refused = (err) => err.statusCode === 400

test('reads a feed under the feed agent, following a redirect', async () => {
  const got = await fetchFeed(`${base}/moved`)
  assert.equal(got.xml, RSS)
  assert.equal(got.finalUrl, `${base}/feed.xml`)
  assert.match(hits[0].ua, /^PermaPressFeedBot\//)
})

test('decodes by the charset the response names, else UTF-8', async () => {
  assert.equal((await fetchFeed(`${base}/latin1.xml`)).xml, RSS)
  assert.equal((await fetchFeed(`${base}/odd.xml`)).xml, RSS)
})

test('refuses internal addresses, bad schemes and malformed URLs', async () => {
  for (const url of [
    'http://169.254.169.254/latest/user-data',
    'http://10.0.0.1/',
    'http://[::1]/',
    'http://localhost/',
    'file:///etc/passwd',
    'not a url',
  ]) {
    await assert.rejects(fetchFeed(url), refused, url)
  }
})

test('refuses a name that resolves to a private address, without a request', async () => {
  await assert.rejects(fetchFeed(`http://private.test:${port}/secret`), refused)
  assert.deepEqual(hits, [])
})

test('refuses a redirect to an internal address', async () => {
  await assert.rejects(fetchFeed(`${base}/to-metadata`), refused)
  await assert.rejects(fetchFeed(`${base}/to-private-name`), refused)
  assert.deepEqual(hits.map((h) => h.url), ['/to-metadata', '/to-private-name'])
})

test("a host's error keeps its status", async () => {
  await assert.rejects(
    fetchFeed(`${base}/missing`),
    (err) => err.statusCode === 502 && err.upstreamStatus === 404,
  )
})

test('stops at the size limit and the time limit', async () => {
  await assert.rejects(fetchFeed(`${base}/feed.xml`, { maxBytes: 10 }), (e) => e.statusCode === 413)
  await assert.rejects(fetchFeed(`${base}/slow`, { timeoutMs: 100 }), (e) => e.statusCode === 504)
})
