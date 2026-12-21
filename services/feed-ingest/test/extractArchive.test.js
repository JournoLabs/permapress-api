import assert from 'node:assert/strict'
import dns from 'node:dns'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { extractFromUrl } from '../src/extractFromUrl.js'
import { ARCHIVE_UA } from '../src/fetchText.js'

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

const POST = `<!DOCTYPE html><html><head><title>A post</title>
<meta property="og:title" content="A post"></head><body><article>
<h1>A post</h1>
<p>The first paragraph of a post long enough for Readability to keep it as the body of
the article, with a few sentences that say nothing in particular about anything.</p>
<p>The second paragraph goes on in the same way so the page reads as an article and not
as a stub, which Readability would otherwise refuse to extract at all.</p>
</article></body></html>`

let server
let base
let seenUa
before(async () => {
  server = createServer((req, res) => {
    seenUa = req.headers['user-agent']
    if (req.url === '/old/') {
      res.writeHead(301, { location: '/post/' })
      res.end()
    } else if (req.url === '/post/') {
      res.writeHead(200, { 'content-type': 'text/html' })
      res.end(POST)
    } else if (req.url === '/busy/') {
      res.writeHead(429, { 'retry-after': '9', 'content-type': 'text/plain' })
      res.end('slow down')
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

test('extract with archive sends the PermaPressArchive user agent', async () => {
  const got = await extractFromUrl(`${base}/post/`, { archive: true })
  assert.equal(seenUa, ARCHIVE_UA)
  assert.match(got.html, /first paragraph/)
  await extractFromUrl(`${base}/post/`)
  assert.notEqual(seenUa, ARCHIVE_UA)
})

test('extract answers finalUrl after a redirect', async () => {
  const got = await extractFromUrl(`${base}/old/`, { archive: true })
  assert.equal(got.finalUrl, `${base}/post/`)
})

test('an archive extract that fails names the upstream status and Retry-After', async () => {
  await assert.rejects(extractFromUrl(`${base}/busy/`, { archive: true }), (err) => {
    assert.equal(err.upstreamStatus, 429)
    assert.equal(err.retryAfter, '9')
    assert.equal(err.finalUrl, `${base}/busy/`)
    return true
  })
})
