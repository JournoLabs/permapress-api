import assert from 'node:assert/strict'
import dns from 'node:dns'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fetchPage } from '../src/fetchPage.js'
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

// “Café”: the curly quotes are bytes windows-1252 has and ISO-8859-1 doesn't.
const cp1252 = (text) =>
  Buffer.from(text.replaceAll('“', '\x93').replaceAll('”', '\x94'), 'latin1')
const page = (head = '') => `<html><head>${head}<title>“Café”</title></head><body></body></html>`
const META = '<meta charset="windows-1252">'
const PRAGMA = '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'
const ENCODED = {
  '/header.html': ['text/html; charset=windows-1252', cp1252(page())],
  '/meta.html': ['text/html', cp1252(page(META))],
  '/pragma.html': ['application/xhtml+xml', cp1252(page(PRAGMA))],
  // Shift_JIS for 日本.
  '/sjis.html': [
    'text/html; charset=Shift_JIS',
    Buffer.concat([Buffer.from('<title>'), Buffer.from([0x93, 0xfa, 0x96, 0x7b])]),
  ],
  '/header-wins.html': ['text/html; charset=utf-8', Buffer.from(page(META))],
  '/undeclared.html': ['text/html', Buffer.from(page())],
  // A label the sniffer knows and TextDecoder refuses.
  '/refused.html': ['text/html', Buffer.from(page('<meta charset="iso-2022-kr">'))],
  '/header.txt': ['text/plain; charset=windows-1252', cp1252('# “Café”')],
  // Text that mentions a charset in a tag doesn't declare one.
  '/meta.txt': ['text/plain', Buffer.from(`# ${META} “Café”`)],
  '/meta.xml': ['application/xml', Buffer.from(`<urlset><!-- x -->${META}“Café”</urlset>`)],
  '/meta.json': ['application/json', Buffer.from(JSON.stringify({ html: page(META) }))],
}

let server
let base
let seenUa
before(async () => {
  server = createServer((req, res) => {
    seenUa = req.headers['user-agent']
    if (req.url in ENCODED) {
      const [type, bytes] = ENCODED[req.url]
      res.writeHead(200, { 'content-type': type })
      res.end(bytes)
    } else if (req.url === '/busy') {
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

test('a page is decoded by the charset its response names', async () => {
  assert.match((await fetchText(`${base}/header.html`)).body, /<title>“Café”</)
  assert.match((await fetchPage(`${base}/header.html`)).html, /<title>“Café”</)
  assert.match((await fetchText(`${base}/sjis.html`)).body, /<title>日本/)
  assert.match((await fetchPage(`${base}/sjis.html`)).html, /<title>日本/)
  assert.match((await fetchText(`${base}/header.txt`)).body, /“Café”/)
})

test('a page whose response names no charset is decoded by its meta tag', async () => {
  for (const path of ['/meta.html', '/pragma.html']) {
    assert.match((await fetchText(`${base}${path}`)).body, /<title>“Café”</, path)
    assert.match((await fetchPage(`${base}${path}`)).html, /<title>“Café”</, path)
  }
  assert.equal((await inspectUrl(`${base}/meta.html`)).page.title, '“Café”')
})

test("the response's charset wins over the page's, and UTF-8 stands in for neither", async () => {
  for (const path of ['/header-wins.html', '/undeclared.html', '/refused.html']) {
    assert.match((await fetchText(`${base}${path}`)).body, /<title>“Café”</, path)
    assert.match((await fetchPage(`${base}${path}`)).html, /<title>“Café”</, path)
  }
})

test('a meta tag in text that is not HTML declares no charset', async () => {
  for (const path of ['/meta.txt', '/meta.xml', '/meta.json']) {
    assert.match((await fetchText(`${base}${path}`)).body, /“Café”/, path)
  }
})
