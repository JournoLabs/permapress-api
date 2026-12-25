import assert from 'node:assert/strict'
import dns from 'node:dns'
import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { gzipSync } from 'node:zlib'
import { classifyUrl } from '../src/classifyUrl.js'
import { fetchFile } from '../src/fetchFile.js'
import { fetchPage } from '../src/fetchPage.js'
import { materializeImages } from '../src/materializeImages.js'
import { isPublicAddress, safeFetch } from '../src/ssrf.js'

// Every name the tests use resolves here; nothing reaches real DNS.
const DNS = {
  'feed-publish': ['172.18.0.5'],
  postgres: ['172.18.0.3'],
  'metadata.example.com': ['169.254.169.254'],
  'cgnat.example.com': ['100.64.0.7'],
  'ula.example.com': ['fd00::1'],
  'linklocal6.example.com': ['fe80::1'],
  'mapped.example.com': ['::ffff:10.0.0.1'],
  'mixed.example.com': ['93.184.216.34', '10.0.0.1'],
  'loopback.example.com': ['127.0.0.1'],
  'fixture.test': ['127.0.0.1'],
  'pinned.test': ['127.0.0.1'],
}

let lookupCalls
beforeEach(() => {
  lookupCalls = []
  mock.method(dns.promises, 'lookup', async (hostname) => {
    lookupCalls.push(hostname)
    const addresses = DNS[hostname]
    if (!addresses) throw Object.assign(new Error(`ENOTFOUND ${hostname}`), { code: 'ENOTFOUND' })
    return addresses.map((address) => ({ address, family: address.includes(':') ? 6 : 4 }))
  })
})
afterEach(() => {
  mock.restoreAll()
})

const MIB = 1024 * 1024
let server
let base
let endlessBytesWritten = 0
before(async () => {
  server = createServer((req, res) => {
    if (req.url === '/ok') {
      res.writeHead(200, { 'content-type': 'text/html' })
      res.end('<p>ok</p>')
    } else if (req.url === '/redirect-metadata') {
      res.writeHead(302, { location: 'http://169.254.169.254/latest/meta-data/' })
      res.end()
    } else if (req.url === '/redirect-internal') {
      res.writeHead(302, { location: 'http://feed-publish:1987/publish' })
      res.end()
    } else if (req.url === '/redirect-mapped') {
      res.writeHead(302, { location: 'http://[::ffff:127.0.0.1]/' })
      res.end()
    } else if (req.url === '/declared-large') {
      res.writeHead(200, { 'content-type': 'image/png', 'content-length': String(50 * 1024 * 1024) })
      res.write(Buffer.alloc(1024))
    } else if (req.url === '/declared-2mib') {
      res.writeHead(200, { 'content-type': 'audio/mpeg', 'content-length': String(2 * MIB) })
      res.write(Buffer.alloc(1024))
      // The rest never comes: only a caller that goes by the declared length gets an answer.
    } else if (req.url === '/streamed-2mib') {
      res.writeHead(200, { 'content-type': 'audio/mpeg' })
      res.end(Buffer.alloc(2 * MIB))
    } else if (req.url === '/gzipped-2mib') {
      const zipped = gzipSync(Buffer.alloc(2 * MIB))
      res.writeHead(200, {
        'content-type': 'audio/mpeg',
        'content-encoding': 'gzip',
        'content-length': String(zipped.length),
      })
      res.end(zipped)
    } else if (req.url === '/endless') {
      // No Content-Length; keeps writing until the client hangs up.
      res.writeHead(200, { 'content-type': 'text/html' })
      const chunk = Buffer.alloc(16 * 1024, 'a')
      const pump = () => {
        while (!res.destroyed && endlessBytesWritten < 200 * 1024 * 1024) {
          endlessBytesWritten += chunk.length
          if (!res.write(chunk)) {
            res.once('drain', pump)
            return
          }
        }
      }
      pump()
    } else {
      res.writeHead(404)
      res.end()
    }
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  base = `http://fixture.test:${server.address().port}`
  process.env.FEED_INGEST_ALLOW_HOSTS = 'fixture.test, pinned.test'
})
after(() => {
  delete process.env.FEED_INGEST_ALLOW_HOSTS
  server.closeAllConnections()
  server.close()
})

async function assertRefused(promise) {
  await assert.rejects(promise, (err) => {
    assert.equal(err.statusCode, 400)
    assert.match(err.message, /not allowed/)
    return true
  })
}

// Shared with permapress_api/auto_publish/tests/test_fetch_text.py, so the two guards
// can't drift apart.
const VECTORS = JSON.parse(readFileSync(new URL('./ssrf-vectors.json', import.meta.url), 'utf8'))

test('isPublicAddress refuses every blocked vector', () => {
  for (const address of VECTORS.blocked) {
    assert.equal(isPublicAddress(address), false, address)
  }
})

test('isPublicAddress passes every public vector', () => {
  for (const address of VECTORS.public) {
    assert.equal(isPublicAddress(address), true, address)
  }
})

test('IP-literal hosts are refused, in any spelling, without a lookup', async () => {
  for (const url of [
    'http://169.254.169.254/latest/meta-data/',
    'http://100.64.0.1/',
    'http://[::1]/',
    'http://[fe80::1]/',
    'http://[fd00::1]/',
    'http://[::ffff:127.0.0.1]/',
    'http://[::ffff:169.254.169.254]/',
    'http://2130706433/',
    'http://0x7f.1/',
    'http://localhost/',
  ]) {
    await assertRefused(fetchPage(url))
  }
  assert.deepEqual(lookupCalls, [])
})

test('names that resolve to a private address are refused, Docker service names included', async () => {
  for (const host of [
    'feed-publish',
    'postgres',
    'metadata.example.com',
    'cgnat.example.com',
    'ula.example.com',
    'linklocal6.example.com',
    'mapped.example.com',
    'loopback.example.com',
  ]) {
    await assertRefused(fetchPage(`http://${host}:1987/`))
  }
})

test('a name with one public and one private address is refused', async () => {
  await assertRefused(fetchPage('https://mixed.example.com/'))
})

test('every caller goes through the guard', async () => {
  await assertRefused(fetchFile('http://feed-publish:1987/'))
  const probe = await classifyUrl('http://postgres:5432/')
  assert.equal(probe.class, 'unknown')
  assert.match(probe.error, /not allowed/)
  const html = '<p><img src="http://metadata.example.com/latest/meta-data/"></p>'
  assert.match(await materializeImages(html, 'https://example.com/'), /metadata\.example\.com/)
  assert.ok(lookupCalls.includes('metadata.example.com'))
})

test('a redirect to a private address is refused on that hop', async () => {
  await assertRefused(fetchPage(`${base}/redirect-metadata`))
  await assertRefused(fetchPage(`${base}/redirect-internal`))
  await assertRefused(fetchFile(`${base}/redirect-mapped`))
  // fetch's own redirect following connects through the same connector.
  await assertRefused(safeFetch(`${base}/redirect-internal`, { redirect: 'follow' }))
})

test('the connection opens to the address the lookup returned', async () => {
  // pinned.test exists only in the stubbed DNS, so this reaches the server only if
  // the socket uses the checked answer. Its own name, so no pooled socket is reused.
  const { html } = await fetchPage(`http://pinned.test:${server.address().port}/ok`)
  assert.equal(html, '<p>ok</p>')
  assert.deepEqual(lookupCalls, ['pinned.test'])
})

test('the allow list names exact hosts', async () => {
  await assertRefused(fetchPage(`http://loopback.example.com:${server.address().port}/ok`))
})

test('a declared Content-Length over the limit is refused before reading', async () => {
  await assert.rejects(fetchFile(`${base}/declared-large`, { maxBytes: 1024 * 1024 }), {
    statusCode: 413,
  })
})

test('a file over keepBytes comes back as its size and type, without bytes', async () => {
  for (const path of ['declared-2mib', 'streamed-2mib', 'gzipped-2mib']) {
    assert.deepEqual(
      await fetchFile(`${base}/${path}`, { keepBytes: MIB, timeoutMs: 10_000 }),
      {
        bytes: null,
        byteLength: 2 * MIB,
        contentType: 'audio/mpeg',
        finalUrl: `${base}/${path}`,
      },
      path,
    )
  }
})

test('a file at keepBytes comes back whole', async () => {
  const file = await fetchFile(`${base}/streamed-2mib`, { keepBytes: 2 * MIB })
  assert.equal(file.byteLength, 2 * MIB)
  assert.equal(file.bytes.byteLength, 2 * MIB)
})

test('keepBytes leaves the 413 past maxBytes', async () => {
  await assert.rejects(fetchFile(`${base}/streamed-2mib`, { keepBytes: 10, maxBytes: MIB }), {
    statusCode: 413,
  })
  await assert.rejects(fetchFile(`${base}/declared-large`, { keepBytes: 10 }), { statusCode: 413 })
})

test('a body without Content-Length stops at maxBytes instead of buffering', async () => {
  endlessBytesWritten = 0
  await assert.rejects(fetchPage(`${base}/endless`, { maxBytes: 256 * 1024 }), {
    statusCode: 413,
  })
  // Give the server a moment to notice the closed socket.
  await new Promise((resolve) => setTimeout(resolve, 50))
  assert.ok(
    endlessBytesWritten < 20 * 1024 * 1024,
    `server wrote ${endlessBytesWritten} bytes after a 256 KB limit`,
  )
})
