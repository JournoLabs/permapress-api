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
<p><img src="/photo.png" alt="A photo"></p>
</article></body></html>`

/** The post with its photo's markup replaced. */
const postWith = (photo) => POST.replace('<img src="/photo.png" alt="A photo">', photo)
const PAGES = {
  '/srcset/': postWith(
    '<img src="/photo.png" srcset="/photo-2x.png 2x" sizes="100vw" alt="A photo">',
  ),
  '/picture/': postWith(
    '<picture><source srcset="/photo.webp" type="image/webp"><img src="/photo.png" alt="A photo"></picture>',
  ),
  '/removed-image/': postWith('<img src="/removed.png" srcset="/removed-2x.png 2x" alt="A photo">'),
  '/untyped-images/': postWith(
    '<img src="/untyped" alt="1"><img src="/octets" alt="2"><img src="/binary" alt="3">',
  ),
}
/** Image answers whose type isn't an image's; undefined sends no Content-Type. */
const ODD_TYPES = {
  '/removed.png': 'text/html; charset=utf-8',
  '/untyped': undefined,
  '/octets': 'application/octet-stream',
  '/binary': 'binary/octet-stream',
}

let server
let base
let seenUa
let seenImageUa
before(async () => {
  server = createServer((req, res) => {
    if (req.url === '/photo.png') {
      seenImageUa = req.headers['user-agent']
      res.writeHead(200, { 'content-type': 'image/png' })
      res.end('png')
      return
    }
    if (req.url in ODD_TYPES) {
      const type = ODD_TYPES[req.url]
      res.writeHead(200, type ? { 'content-type': type } : {})
      res.end('bytes')
      return
    }
    if (req.url in PAGES) {
      res.writeHead(200, { 'content-type': 'text/html' })
      res.end(PAGES[req.url])
      return
    }
    seenUa = req.headers['user-agent']
    if (req.url === '/loop/') {
      res.writeHead(302, { location: '/loop/' })
      res.end()
    } else if (req.url === '/old/') {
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

test('extract with archive sends the PermaPressArchive user agent, for images too', async () => {
  const got = await extractFromUrl(`${base}/post/`, { archive: true })
  assert.equal(seenUa, ARCHIVE_UA)
  assert.equal(seenImageUa, ARCHIVE_UA)
  assert.match(got.html, /src="data:image\/png;base64,/)
  assert.match(got.html, /first paragraph/)
  await extractFromUrl(`${base}/post/`)
  assert.match(seenUa, /^PermapressFeedExtract\//)
  assert.match(seenImageUa, /^PermapressFeedExtract\//)
})

test('a stored image drops the srcset and sizes browsers would prefer to it', async () => {
  const { html } = await extractFromUrl(`${base}/srcset/`)
  assert.match(html, /src="data:image\/png;base64,/)
  assert.doesNotMatch(html, /srcset|sizes|photo-2x/)
})

test("a stored image in a picture drops the picture's sources", async () => {
  const { html } = await extractFromUrl(`${base}/picture/`)
  assert.match(html, /<picture><img [^>]*src="data:image\/png;base64,/)
  assert.doesNotMatch(html, /<source|photo\.webp/)
})

test('a 200 answer that is not an image leaves the image as it was', async () => {
  const { html } = await extractFromUrl(`${base}/removed-image/`)
  assert.doesNotMatch(html, /data:/)
  assert.match(html, /src="[^"]*\/removed\.png"/)
  assert.match(html, /srcset="[^"]*\/removed-2x\.png 2x"/)
})

test('an image with no type, or a generic one, is stored as a JPEG', async () => {
  const { html } = await extractFromUrl(`${base}/untyped-images/`)
  assert.equal(html.match(/src="data:image\/jpeg;base64,/g)?.length, 3)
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

test('an archive extract of a redirect loop names the redirect status', async () => {
  await assert.rejects(extractFromUrl(`${base}/loop/`, { archive: true }), (err) => {
    assert.equal(err.statusCode, 502)
    assert.equal(err.upstreamStatus, 302)
    assert.equal(err.finalUrl, `${base}/loop/`)
    return true
  })
})
