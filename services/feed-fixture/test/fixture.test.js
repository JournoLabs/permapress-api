import assert from 'node:assert/strict'
import { mkdtempSync } from 'node:fs'
import { createServer, request as httpRequest } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { createHandler, parseSiteHosts } from '../src/index.js'
import { hueFor, joinNames, pngFor, renderArticle, renderAtom, renderRss } from '../src/render.js'
import { authorsOf, createStore, mockAuthor, SEED_ITEM_COUNT } from '../src/store.js'

const BASE = 'http://feed-fixture:1988'

test('a new feed starts with three items, newest first', () => {
  const store = createStore()
  const feed = store.feed('demo')
  assert.equal(feed.items.length, SEED_ITEM_COUNT)
  assert.deepEqual(
    feed.items.map((i) => i.id),
    [3, 2, 1],
  )
  assert.ok(feed.items[0].pubDate > feed.items[2].pubDate)
})

test('added items go first and get the next sequence number', () => {
  const store = createStore()
  const item = store.addItem('demo', 'no-body', { category: 'sports' })
  assert.equal(item.id, 4)
  assert.equal(item.html, null)
  assert.equal(item.category, 'sports')
  assert.equal(store.feed('demo').items[0].id, 4)
})

test('editing keeps the guid; reset makes new ones', () => {
  const store = createStore()
  const before = store.feed('demo').items[0].guid
  const edited = store.editItem('demo', 3, { title: 'Changed', guid: 'ignored' })
  assert.equal(edited.title, 'Changed')
  assert.equal(edited.guid, before)

  store.reset('demo')
  assert.notEqual(store.feed('demo').items[0].guid, before)
  assert.equal(store.feed('demo').items.length, SEED_ITEM_COUNT)
})

test('state survives a restart', () => {
  const statePath = join(mkdtempSync(join(tmpdir(), 'feed-fixture-')), 'state.json')
  const first = createStore({ statePath })
  const item = first.addItem('demo')
  const second = createStore({ statePath })
  assert.equal(second.feed('demo').items[0].guid, item.guid)
})

test('feed names and presets are checked', () => {
  const store = createStore()
  assert.throws(() => store.feed('../etc'), /lowercase/)
  assert.throws(() => store.addItem('demo', 'nope'), /Unknown preset/)
})

test('RSS writes content:encoded only when the item has a body', () => {
  const store = createStore()
  store.addItem('demo', 'no-body')
  store.addItem('demo', 'image')
  store.addItem('demo', 'no-guid')
  const xml = renderRss(store.feed('demo'), BASE)
  assert.equal((xml.match(/<item>/g) ?? []).length, 6)
  assert.equal((xml.match(/<content:encoded>/g) ?? []).length, 5)
  assert.equal((xml.match(/<guid /g) ?? []).length, 5)
  assert.match(xml, /<enclosure url="http:\/\/feed-fixture:1988\/feeds\/demo\/media\/5\.png" type="image\/png"/)
  assert.match(xml, /<link>http:\/\/feed-fixture:1988\/feeds\/demo\/articles\/4<\/link>/)
})

test('Atom falls back to the link for id when there is no guid', () => {
  const store = createStore()
  store.addItem('demo', 'no-guid')
  const xml = renderAtom(store.feed('demo'), BASE)
  assert.match(xml, /<id>http:\/\/feed-fixture:1988\/feeds\/demo\/articles\/4<\/id>/)
})

test('generated colours skip the seal and press bands', () => {
  for (let id = 0; id < 200; id++) {
    const h = hueFor(id)
    assert.ok(!(h >= 190 && h <= 225), `hue ${h} is seal`)
    assert.ok(!(h >= 275 && h <= 310), `hue ${h} is press`)
  }
  assert.deepEqual([...pngFor(1).subarray(1, 4)], [0x50, 0x4e, 0x47])
})

/** A seeded generator, so author deals are the same every run. */
function seeded(seed = 1) {
  let a = seed
  return () => {
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

test('without author settings every item has one Fixture Author, and overrides still work', () => {
  const store = createStore()
  assert.deepEqual(authorsOf(store.feed('demo').items[0]), [{ name: 'Fixture Author' }])
  assert.deepEqual(store.addItem('demo', 'complete', { author: 'Solo' }).authors, [{ name: 'Solo' }])
  assert.deepEqual(store.addItem('demo', 'complete', { authors: ['A', { name: 'B', email: 'b@example.com' }] }).authors, [
    { name: 'A' },
    { name: 'B', email: 'b@example.com' },
  ])
  assert.deepEqual(store.addItem('demo', 'link-only').authors, [])
  assert.deepEqual(store.editItem('demo', 1, { author: null }).authors, [])
})

test('items saved with a single author string still render', () => {
  assert.deepEqual(authorsOf({ author: 'Old' }), [{ name: 'Old' }])
})

test('mock authors are stable and distinct', () => {
  assert.deepEqual(mockAuthor(0), mockAuthor(0))
  const names = new Set(Array.from({ length: 400 }, (_, i) => mockAuthor(i).name))
  assert.equal(names.size, 400)
  assert.match(mockAuthor(3).email, /@example\.com$/)
})

test('one author per item deals from the pool, and the pool spreads across items', () => {
  const store = createStore({ random: seeded(7) })
  store.setAuthors('demo', { count: 4, perItem: 'one' })
  for (let i = 0; i < 30; i++) store.addItem('demo')
  const feed = store.feed('demo')
  const pool = feed.authorship.pool.map((a) => a.name)
  assert.equal(pool.length, 4)
  const used = new Set()
  for (const item of feed.items) {
    assert.equal(item.authors.length, 1)
    assert.ok(pool.includes(item.authors[0].name))
    used.add(item.authors[0].name)
  }
  assert.equal(used.size, 4, 'every author in the pool turns up')
})

test('several authors per item gives 2 to maxPerItem different authors', () => {
  const store = createStore({ random: seeded(3) })
  store.setAuthors('demo', { count: 6, perItem: 'many', maxPerItem: 4 })
  for (let i = 0; i < 30; i++) store.addItem('demo')
  const counts = new Set()
  for (const item of store.feed('demo').items) {
    const names = item.authors.map((a) => a.name)
    assert.ok(names.length >= 2 && names.length <= 4, `${names.length} authors`)
    assert.equal(new Set(names).size, names.length, 'no author twice on one item')
    counts.add(names.length)
  }
  assert.deepEqual([...counts].sort(), [2, 3, 4])
})

test('setting authors redeals existing items in place; reset keeps the settings', () => {
  const store = createStore({ random: seeded(5) })
  const guid = store.feed('demo').items[0].guid
  store.setAuthors('demo', { count: 3, perItem: 'one' })
  const item = store.feed('demo').items[0]
  assert.equal(item.guid, guid)
  assert.notEqual(item.authors[0].name, 'Fixture Author')

  store.reset('demo')
  assert.equal(store.feed('demo').authorship.count, 3)
  assert.notEqual(store.feed('demo').items[0].authors[0].name, 'Fixture Author')

  store.setAuthors('demo', {})
  assert.equal(store.feed('demo').authorship, null)
  assert.deepEqual(store.feed('demo').items[0].authors, [{ name: 'Fixture Author' }])

  store.setAuthors('demo', { count: 0 })
  assert.deepEqual(store.feed('demo').items[0].authors, [])
})

test('author settings are checked', () => {
  const store = createStore()
  assert.throws(() => store.setAuthors('demo', { count: 51 }), /count is 0 to 50/)
  assert.throws(() => store.setAuthors('demo', { count: 3, perItem: 'all' }), /perItem/)
  assert.throws(() => store.setAuthors('demo', { count: 3, maxPerItem: 1 }), /maxPerItem/)
  assert.throws(() => store.setAuthors('demo', { count: 3, byline: 'csv' }), /byline/)
})

test('several authors render one element each, or joined in one', () => {
  const store = createStore({ random: seeded(9) })
  store.feed('demo')
  store.setAuthors('demo', { count: 5, perItem: 'many', maxPerItem: 3 })
  const item = store.feed('demo').items[0]
  const n = item.authors.length

  const rss = renderRss(store.feed('demo'), BASE)
  const firstRssItem = rss.slice(rss.indexOf('<item>'), rss.indexOf('</item>'))
  assert.equal((firstRssItem.match(/<dc:creator>/g) ?? []).length, n)

  const atom = renderAtom(store.feed('demo'), BASE)
  const firstEntry = atom.slice(atom.indexOf('<entry>'), atom.indexOf('</entry>'))
  assert.equal((firstEntry.match(/<author>/g) ?? []).length, n)
  assert.match(firstEntry, new RegExp(`<email>${item.authors[0].email}</email>`))

  const page = renderArticle(store.feed('demo'), item)
  assert.equal((page.match(/rel="author"/g) ?? []).length, n)

  store.setAuthors('demo', { count: 5, perItem: 'many', maxPerItem: 3, byline: 'joined' })
  const joined = store.feed('demo').items[0]
  const rss2 = renderRss(store.feed('demo'), BASE)
  const firstJoined = rss2.slice(rss2.indexOf('<item>'), rss2.indexOf('</item>'))
  assert.equal((firstJoined.match(/<dc:creator>/g) ?? []).length, 1)
  assert.match(firstJoined, new RegExp(`<dc:creator>${joinNames(joined.authors)}</dc:creator>`))
})

test('joinNames', () => {
  assert.equal(joinNames([{ name: 'A' }]), 'A')
  assert.equal(joinNames([{ name: 'A' }, { name: 'B' }]), 'A and B')
  assert.equal(joinNames([{ name: 'A' }, { name: 'B' }, { name: 'C' }]), 'A, B and C')
})

async function withServer(fn, { autocreate } = {}) {
  const store = createStore()
  const handle = createHandler({ store, baseUrl: BASE, autocreate })
  const server = createServer((req, res) => {
    handle(req, res).catch((err) => {
      res.writeHead(err.statusCode ?? 500)
      res.end(err.message)
    })
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  try {
    await fn(`http://127.0.0.1:${port}`)
  } finally {
    server.close()
  }
}

test('HTTP: add an item, read it in the feed, fail and recover', async () => {
  await withServer(async (url) => {
    const added = await fetch(`${url}/feeds/demo/items`, {
      method: 'POST',
      body: JSON.stringify({ preset: 'complete', title: 'Hello' }),
    }).then((r) => r.json())
    assert.equal(added.title, 'Hello')

    const rss = await fetch(`${url}/feeds/demo.xml`)
    assert.equal(rss.status, 200)
    assert.match(rss.headers.get('content-type'), /rss\+xml/)
    assert.match(await rss.text(), /<title>Hello<\/title>/)

    await fetch(`${url}/feeds/demo/fail`, { method: 'POST', body: '{"status":503}' })
    assert.equal((await fetch(`${url}/feeds/demo.xml`)).status, 503)
    await fetch(`${url}/feeds/demo/fail`, { method: 'POST', body: '{}' })
    assert.equal((await fetch(`${url}/feeds/demo.xml`)).status, 200)

    const article = await fetch(`${url}/feeds/demo/articles/${added.id}`).then((r) => r.text())
    assert.match(article, /<h1>Hello<\/h1>/)
    const png = await fetch(`${url}/feeds/demo/media/1.png`)
    assert.equal(png.headers.get('content-type'), 'image/png')
    const head = await fetch(`${url}/feeds/demo/media/1.png`, { method: 'HEAD' })
    assert.equal(head.status, 200)
    assert.equal(head.headers.get('content-type'), 'image/png')
  })
})

test('HTTP: set authors, then read them in the feed and on the control page', async () => {
  await withServer(async (url) => {
    const feed = await fetch(`${url}/feeds/demo/authors`, {
      method: 'POST',
      body: JSON.stringify({ count: 8, perItem: 'many' }),
    }).then((r) => r.json())
    assert.equal(feed.authorship.pool.length, 8)
    const rss = await fetch(`${url}/feeds/demo.xml`).then((r) => r.text())
    assert.ok((rss.match(/<dc:creator>/g) ?? []).length >= 6, 'three items, at least two authors each')
    const page = await fetch(`${url}/`).then((r) => r.text())
    assert.match(page, /8 mock authors, 2 to 3 per item/)
    const bad = await fetch(`${url}/feeds/demo/authors`, { method: 'POST', body: '{"count":-1}' })
    assert.equal(bad.status, 400)
  })
})

test('HTTP: with autocreate off, public reads 404 until a control route creates the feed', async () => {
  await withServer(
    async (url) => {
      assert.equal((await fetch(`${url}/feeds/nope.xml`)).status, 404)
      assert.equal((await fetch(`${url}/feeds/nope/articles/1`)).status, 404)
      assert.equal((await fetch(`${url}/feeds/nope/media/1.png`)).status, 404)
      assert.equal((await fetch(`${url}/feeds/nope.xml`)).status, 404, 'a read must not have created it')

      await fetch(`${url}/feeds/nope/reset`, { method: 'POST' })
      assert.equal((await fetch(`${url}/feeds/nope.xml`)).status, 200)
      assert.equal((await fetch(`${url}/feeds/nope/media/1.png`)).status, 200)
    },
    { autocreate: false },
  )
})

// --- Sites (archive migration) ---

async function withSites(fn, { statePath } = {}) {
  const store = createStore({ statePath })
  const handle = createHandler({ store, baseUrl: BASE, sites: { 'ghost.test': 'ghost' } })
  const server = createServer((req, res) => {
    handle(req, res).catch((err) => {
      res.writeHead(err.statusCode ?? 500)
      res.end(err.message)
    })
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  /** fetch can't set Host, so requests go through node:http. */
  const request = (path, { method = 'GET', body, host = 'ghost.test' } = {}) =>
    new Promise((resolve, reject) => {
      const req = httpRequest({ host: '127.0.0.1', port, path, method, headers: host ? { Host: host } : {} }, (res) => {
        const chunks = []
        res.on('data', (c) => chunks.push(c))
        res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, text: Buffer.concat(chunks).toString('utf8') }))
      })
      req.on('error', reject)
      req.end(body ? JSON.stringify(body) : undefined)
    })
  try {
    await fn(request)
  } finally {
    server.close()
  }
}

test('sites: an unset site serves the default forty posts', async () => {
  await withSites(async (request) => {
    const truth = JSON.parse((await request('/_truth.json')).text)
    assert.equal(truth.profile, 'ghost')
    assert.equal(truth.posts.filter((p) => p.kind === 'post').length, 40)
    const post = truth.posts[0]
    assert.equal(post.url, post.canonicalUrl)
    assert.ok(post.url.startsWith('https://ghost.test/'))
    assert.equal((await request(new URL(post.url).pathname)).status, 200)
  })
})

test('sites: control sets the config; truth lists redirects and copies as aliases', async () => {
  await withSites(async (request) => {
    const set = await request('/_control/site', {
      method: 'POST',
      body: { posts: 12, defects: { redirects: 1, duplicateCanonical: 1 } },
    })
    assert.equal(set.status, 200)
    const truth = JSON.parse((await request('/_truth.json')).text)
    assert.equal(truth.posts.filter((p) => p.kind === 'post').length, 12)
    const moved = truth.posts.find((p) => p.aliases.some((a) => a.includes('/old/')))
    const old = moved.aliases.find((a) => a.includes('/old/'))
    const res = await request(new URL(old).pathname)
    assert.equal(res.status, 301)
    assert.equal(res.headers.location, moved.url)
    assert.ok(truth.posts.some((p) => p.aliases.some((a) => a.endsWith('-copy/'))))

    assert.equal((await request('/_control/site', { method: 'POST', body: { posts: 9999 } })).status, 400)
    const reset = JSON.parse((await request('/_control/reset', { method: 'POST' })).text)
    assert.equal(reset.posts, 40)
  })
})

test('sites: every nth request is rate limited', async () => {
  await withSites(async (request) => {
    await request('/_control/site', { method: 'POST', body: { defects: { rateLimitEvery: 3 } } })
    assert.equal((await request('/')).status, 200)
    assert.equal((await request('/')).status, 200)
    const third = await request('/')
    assert.equal(third.status, 429)
    assert.equal(third.headers['retry-after'], '1')
  })
})

test('sites: the config survives a restart', async () => {
  const statePath = join(mkdtempSync(join(tmpdir(), 'feed-fixture-')), 'state.json')
  await withSites(async (request) => {
    await request('/_control/site', { method: 'POST', body: { posts: 7 } })
  }, { statePath })
  await withSites(async (request) => {
    const truth = JSON.parse((await request('/_truth.json')).text)
    assert.equal(truth.posts.length, 7)
  }, { statePath })
})

test('sites: feeds are not served on a site host, and still are without one', async () => {
  await withSites(async (request) => {
    assert.equal((await request('/feeds/demo.xml')).status, 404)
    assert.equal((await request('/feeds/demo.xml', { host: 'fixtures.test' })).status, 200)
  })
})

test('sites: FEED_FIXTURE_SITES parses into hosts', () => {
  assert.deepEqual(parseSiteHosts('ghost=a.test, substack=b.test'), { 'a.test': 'ghost', 'b.test': 'substack' })
  assert.deepEqual(parseSiteHosts(undefined), {})
  assert.throws(() => parseSiteHosts('medium=c.test'), /medium/)
})

test('a control request past 1 MiB is refused as a 413', async () => {
  const handle = createHandler({ store: createStore(), baseUrl: BASE })
  let refused
  const server = createServer((req, res) => {
    handle(req, res).catch((err) => {
      refused = err
      res.statusCode = err.statusCode ?? 500
      res.end()
    })
  }).listen(0, '127.0.0.1')
  await new Promise((resolve) => server.once('listening', resolve))
  try {
    const res = await fetch(`http://127.0.0.1:${server.address().port}/feeds/demo/items`, {
      method: 'POST',
      body: JSON.stringify({ html: 'x'.repeat(1024 * 1024) }),
    })
    assert.equal(res.status, 413)
    assert.equal(refused.message, 'The request is larger than 1 MiB')
  } finally {
    server.close()
  }
})
