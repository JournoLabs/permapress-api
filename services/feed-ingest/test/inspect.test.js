import assert from 'node:assert/strict'
import { test } from 'node:test'
import { buildSite, normalizeSiteConfig } from '../../feed-fixture/src/sites.js'
import { postUrl, renderSite } from '../../feed-fixture/src/siteRender.js'
import { inspectHtml } from '../src/inspectPage.js'

const DEFECTS = { paywalled: 0.2, notAPost: 3, noDate: 2 }

for (const profile of ['ghost', 'substack', 'wordpress', 'plain']) {
  const base = `https://${profile}.test`
  const site = buildSite(`${profile}.test`, normalizeSiteConfig(profile, { posts: 30, defects: DEFECTS }))

  test(`${profile}: Inspect agrees with truth on every post`, () => {
    for (const post of site.posts) {
      const url = postUrl(site, post, base)
      const { body } = renderSite(site, base, new URL(url).pathname, new URLSearchParams())
      const got = inspectHtml(body, url)
      if (post.kind === 'not-a-post') {
        assert.equal(got.isPost, false, url)
        continue
      }
      assert.equal(got.isPost, true, url)
      assert.equal(got.title, post.title)
      assert.equal(got.datePublished ?? null, post.datePublished)
      assert.deepEqual(got.authors, post.authors)
      assert.equal(got.canonicalUrl, url)
      assert.ok(got.wordEstimate > 0)
      assert.equal(got.imageCount, post.images.length)
      // plain has no marker: its paywalled posts are checked in the next tests
      if (profile !== 'plain') {
        assert.equal(got.access, post.access === 'paywalled' ? 'paywalled' : 'public', url)
      }
      if (got.access === 'paywalled') assert.ok(got.accessSignal)
    }
  })
}

const article = ({ head = '', body }) => `<!doctype html><html><head><title>A post</title>
<meta property="og:type" content="article">${head}</head>
<body><nav><a href="/">Home</a></nav><article><h1>A post</h1>${body}</article>
<footer>Footer</footer></body></html>`

const words = (n, word = 'harbour') => Array.from({ length: n }, () => word).join(' ')

test('a page that states 1,200 words and shows 150 is unknown, short-body', () => {
  const html = article({
    head: '<script type="application/ld+json">{"@type":"BlogPosting","headline":"A post","wordCount":1200}</script>',
    body: `<p>${words(75)}.</p><p>${words(75, 'ledger')}.</p>`,
  })
  const got = inspectHtml(html, 'https://example.com/a-post/')
  assert.equal(got.statedWords, 1200)
  assert.equal(got.access, 'unknown')
  assert.equal(got.accessSignal, 'short-body')
})

test('a reading time in minutes is a stated length', () => {
  const html = article({
    head: '<meta name="twitter:label1" content="Reading time"><meta name="twitter:data1" content="6 min read">',
    body: `<p>${words(120)}.</p>`,
  })
  const got = inspectHtml(html, 'https://example.com/a-post/')
  assert.equal(got.statedWords, 6 * 230)
  assert.equal(got.access, 'unknown')
})

test('a short page ending "Subscribe to keep reading" is unknown, subscribe-end', () => {
  const html = article({
    body: `<p>${words(60)}.</p><p>${words(60, 'ledger')}.</p><p>Subscribe to keep reading this post.</p>`,
  })
  const got = inspectHtml(html, 'https://example.com/a-post/')
  assert.equal(got.access, 'unknown')
  assert.equal(got.accessSignal, 'subscribe-end')
})

test('a long post that mentions subscribing at the end stays public', () => {
  const html = article({
    head: '<meta name="generator" content="WordPress 6.7">',
    body: `${Array.from({ length: 8 }, () => `<p>${words(50)}.</p>`).join('')}<p>Subscribe for more.</p>`,
  })
  assert.equal(inspectHtml(html, 'https://example.com/a-post/').access, 'public')
})

test('an About page with og:type website is not a post', () => {
  const html = `<!doctype html><html><head><title>About</title>
<meta property="og:type" content="website"></head><body><p>${words(80)}</p></body></html>`
  assert.equal(inspectHtml(html, 'https://example.com/about/').isPost, false)
})

test('a JSON-LD post type is a post even when og:type says website', () => {
  const html = `<html><head><meta property="og:type" content="website">
<script type="application/ld+json">{"@type":"BlogPosting","headline":"x"}</script></head>
<body><p>${words(80)}</p></body></html>`
  assert.equal(inspectHtml(html, 'https://example.com/a-post/').isPost, true)
})

test('JSON-LD that names only other types is not a post; no signal at all is a post', () => {
  const other = `<html><head><script type="application/ld+json">{"@type":"WebPage"}</script></head>
<body><p>${words(80)}</p></body></html>`
  assert.equal(inspectHtml(other, 'https://example.com/x').isPost, false)
  const none = `<html><head><title>x</title></head><body><article><p>${words(80)}</p></article></body></html>`
  assert.equal(inspectHtml(none, 'https://example.com/x').isPost, true)
})

test('reads the date in the spec order, authors, image, tags and feeds', () => {
  const html = article({
    head: [
      '<meta property="article:published_time" content="2024-02-02T00:00:00Z">',
      '<script type="application/ld+json">{"@graph":[{"@type":"WebSite"},{"@type":"Article","datePublished":"2024-01-01T00:00:00Z","author":"Ada Lovelace"}]}</script>',
      '<meta property="og:image" content="/img/a.png">',
      '<meta property="article:tag" content="Council"><meta property="article:tag" content="Budget">',
      '<link rel="alternate" type="application/rss+xml" href="/rss/">',
      '<link rel="alternate" type="application/atom+xml" href="https://example.com/atom.xml">',
      '<link rel="alternate" hreflang="fr" href="/fr/">',
    ].join(''),
    body: `<time datetime="2023-01-01">x</time><p>${words(80)}</p>`,
  })
  const got = inspectHtml(html, 'https://example.com/blog/a-post/')
  assert.equal(got.datePublished, '2024-01-01T00:00:00Z')
  assert.deepEqual(got.authors, ['Ada Lovelace'])
  assert.equal(got.featureImageUrl, 'https://example.com/img/a.png')
  assert.deepEqual(got.tags, ['Council', 'Budget'])
  assert.deepEqual(got.feedUrls, ['https://example.com/rss/', 'https://example.com/atom.xml'])
  assert.deepEqual(got.jsonLdTypes, ['WebSite', 'Article'])
})

test('without JSON-LD, the date falls to article:published_time, then <time> in the article', () => {
  const meta = article({
    head: '<meta property="article:published_time" content="2024-02-02T00:00:00Z">',
    body: `<p>${words(80)}</p>`,
  })
  assert.equal(inspectHtml(meta, 'https://example.com/a').datePublished, '2024-02-02T00:00:00Z')
  const time = `<html><body><time datetime="2020-01-01">no</time><article>
<time datetime="2021-05-05">5 May</time><p>${words(80)}</p></article></body></html>`
  assert.equal(inspectHtml(time, 'https://example.com/a').datePublished, '2021-05-05')
})

test('authors fall back to meta author, then article:author values that are not URLs', () => {
  const named = article({ head: '<meta name="author" content="Grace Hopper">', body: `<p>${words(80)}</p>` })
  assert.deepEqual(inspectHtml(named, 'https://example.com/a').authors, ['Grace Hopper'])
  const og = article({
    head: '<meta property="article:author" content="https://facebook.com/x"><meta property="article:author" content="Ida B. Wells">',
    body: `<p>${words(80)}</p>`,
  })
  assert.deepEqual(inspectHtml(og, 'https://example.com/a').authors, ['Ida B. Wells'])
})

test('isAccessibleForFree false is paywalled', () => {
  for (const value of ['false', '"False"']) {
    const html = article({
      head: `<script type="application/ld+json">{"@type":"Article","headline":"A post","isAccessibleForFree":${value}}</script>`,
      body: `<p>${words(80)}.</p>`,
    })
    const got = inspectHtml(html, 'https://example.com/a-post/')
    assert.equal(got.access, 'paywalled', value)
    assert.equal(got.accessSignal, 'isAccessibleForFree')
  }
})

test('content_tier locked is paywalled', () => {
  for (const tier of ['locked', 'metered']) {
    const html = article({
      head: `<meta property="article:content_tier" content="${tier}">`,
      body: `<p>${words(80)}.</p>`,
    })
    const got = inspectHtml(html, 'https://example.com/a-post/')
    assert.equal(got.access, 'paywalled', tier)
    assert.equal(got.accessSignal, 'content-tier')
  }
  const free = article({ head: '<meta property="article:content_tier" content="free">', body: `<p>${words(80)}.</p>` })
  assert.equal(inspectHtml(free, 'https://example.com/a-post/').access, 'public')
})

const longEndingInSubscribe = (head = '') =>
  article({
    head,
    body: `${Array.from({ length: 8 }, () => `<p>${words(50)}.</p>`).join('')}<p>Subscribe to keep reading.</p>`,
  })

test('a closing subscribe prompt on a site with no platform is unknown at any length', () => {
  const got = inspectHtml(longEndingInSubscribe(), 'https://example.com/a-post/')
  assert.equal(got.access, 'unknown')
  assert.equal(got.accessSignal, 'subscribe-end')
})

test('a closing subscribe prompt on a Ghost site over 300 words stays public', () => {
  const html = longEndingInSubscribe('<meta name="generator" content="Ghost 5.96">')
  assert.equal(inspectHtml(html, 'https://example.com/a-post/').access, 'public')
})

test('a plain paywalled post renders one of the three signals', () => {
  const site = buildSite('plain.test', normalizeSiteConfig('plain', { posts: 30, defects: { paywalled: 0.3 } }))
  const paid = site.posts.filter((p) => p.access === 'paywalled')
  assert.ok(paid.length >= 3)
  const seen = new Set()
  for (const post of paid) {
    const url = postUrl(site, post, 'https://plain.test')
    const { body } = renderSite(site, 'https://plain.test', new URL(url).pathname, new URLSearchParams())
    const got = inspectHtml(body, url)
    assert.notEqual(got.access, 'public', url)
    assert.equal(got.accessSignal, post.accessSignal, url)
    seen.add(post.accessSignal)
  }
  assert.deepEqual([...seen].sort(), ['content-tier', 'isAccessibleForFree', 'subscribe-end'])
  for (const post of site.posts.filter((p) => p.access === 'public')) assert.equal(post.accessSignal, undefined)
})
