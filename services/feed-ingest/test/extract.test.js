import assert from 'node:assert/strict'
import test from 'node:test'
import { assertSafeHttpUrl, isBlockedHost } from '../src/ssrf.js'
import {
  extractDatePublished,
  extractJsonLdTypes,
  extractPageImages,
  extractPageMetadata,
  processHtml,
} from '../src/extractArticle.js'
import { JSDOM } from 'jsdom'
import { normalizeBody } from '../src/normalizeBody.js'

test('isBlockedHost rejects private and local hosts', () => {
  assert.equal(isBlockedHost('localhost'), true)
  assert.equal(isBlockedHost('127.0.0.1'), true)
  assert.equal(isBlockedHost('10.0.0.1'), true)
  assert.equal(isBlockedHost('192.168.1.1'), true)
  assert.equal(isBlockedHost('172.16.0.1'), true)
  assert.equal(isBlockedHost('foo.local'), true)
  assert.equal(isBlockedHost('example.com'), false)
})

test('assertSafeHttpUrl rejects blocked hosts', () => {
  assert.throws(() => assertSafeHttpUrl('http://127.0.0.1/x'), /not allowed/)
  assert.throws(() => assertSafeHttpUrl('ftp://example.com/x'), /http\(s\)/)
  assert.doesNotThrow(() => assertSafeHttpUrl('https://example.com/post'))
})

const ARTICLE_HTML = `<!DOCTYPE html>
<html>
<head>
  <title>Ignored Title Tab</title>
  <meta property="og:title" content="Hello Article" />
  <meta property="og:description" content="A short dek about the piece." />
  <meta property="og:image" content="https://cdn.example.com/hero.jpg" />
</head>
<body>
  <nav>Site nav</nav>
  <article>
    <h1>Hello Article</h1>
    <p>A short dek about the piece.</p>
    <p>This is the first paragraph of the article body with enough text for Readability to score it as the main content of the page.</p>
    <p>This is the second paragraph continuing the story so the extractor has multiple block candidates to work with.</p>
    <p>Third paragraph keeps the density high enough that chrome and nav are discarded.</p>
  </article>
  <aside>Related junk</aside>
  <footer>Footer</footer>
</body>
</html>`

test('processHtml extracts article body and metadata', () => {
  const { processedHtml, metadata } = processHtml(
    ARTICLE_HTML,
    'https://example.com/posts/hello',
  )
  assert.ok(processedHtml.length > 50)
  assert.match(processedHtml, /first paragraph/i)
  // Readability may drop the page h1; title still comes from og/meta (0119 archival).
  assert.equal(metadata.title, 'Hello Article')
  assert.equal(metadata.summary, 'A short dek about the piece.')
  assert.equal(metadata.featuredImageUrl, 'https://cdn.example.com/hero.jpg')
})

const RELATIVE_HTML = ARTICLE_HTML.replace(
  '</head>',
  '<link rel="apple-touch-icon" href="icon.png" /></head>',
).replace('<p>Third', '<p><img src="img/hero.png" alt="Hero" /> <a href="../about">About</a></p><p>Third')

test('processHtml resolves relative URLs against the page, keeping its scheme and path', () => {
  const { processedHtml, metadata } = processHtml(RELATIVE_HTML, 'http://blog.example.com:8080/2026/post')
  assert.match(processedHtml, /src="http:\/\/blog\.example\.com:8080\/2026\/img\/hero\.png"/)
  assert.match(processedHtml, /href="http:\/\/blog\.example\.com:8080\/about"/)
  assert.deepEqual(metadata.icons, [{ url: 'http://blog.example.com:8080/2026/icon.png' }])
})

test("processHtml resolves relative URLs against the page's own base href", () => {
  const html = RELATIVE_HTML.replace('<head>', '<head><base href="/assets/" />')
  const { processedHtml, metadata } = processHtml(html, 'https://example.com/2026/post')
  assert.match(processedHtml, /src="https:\/\/example\.com\/assets\/img\/hero\.png"/)
  assert.deepEqual(metadata.icons, [{ url: 'https://example.com/assets/icon.png' }])
})

test('processHtml fails when there is no article content', () => {
  assert.throws(
    () =>
      processHtml(
        '<html><head><title>Empty</title></head><body></body></html>',
        'https://example.com/empty',
      ),
    /Could not extract/,
  )
})

test('processHtml fails for SPA shells that only have a meta dek', () => {
  const spa = `<!DOCTYPE html>
<html>
<head>
  <title>SPA Title</title>
  <meta property="og:title" content="SPA Story" />
  <meta property="og:description" content="Highlights

Line two of the dek." />
  <script type="application/ld+json">{"@type":"NewsArticle","headline":"SPA Story","description":"Highlights\\n\\nLine two of the dek."}</script>
</head>
<body><div id="root"></div></body>
</html>`
  assert.throws(
    () => processHtml(spa, 'https://example.com/spa-post'),
    /Could not extract/,
  )
})

test('processHtml uses JSON-LD articleBody when Readability finds no body', () => {
  const spa = `<!DOCTYPE html>
<html>
<head>
  <title>SPA Title</title>
  <meta property="og:title" content="SPA Story" />
  <meta property="og:description" content="A truncated dek…" />
  <script type="application/ld+json">{"@type":"NewsArticle","headline":"SPA Story","description":"A truncated dek…","articleBody":"Full paragraph one.\\n\\nFull paragraph two."}</script>
</head>
<body><div id="root"></div></body>
</html>`
  const { processedHtml, metadata } = processHtml(
    spa,
    'https://example.com/spa-post',
  )
  assert.match(processedHtml, /Full paragraph one/)
  assert.match(processedHtml, /Full paragraph two/)
  assert.equal(metadata.title, 'SPA Story')
  assert.match(metadata.summary ?? '', /truncated/)
})

function docOf(head, body = '') {
  return new JSDOM(`<!DOCTYPE html><html><head>${head}</head><body>${body}</body></html>`).window.document
}

test('extractPageMetadata reads og:site_name, and not the JSON-LD publisher', () => {
  const og = docOf('<meta property="og:site_name" content="The Tidewater Ledger" />')
  assert.equal(extractPageMetadata(og, 'https://example.com/a').siteName, 'The Tidewater Ledger')
  const ld = docOf(
    '<script type="application/ld+json">{"@type":"Article","publisher":{"@type":"Organization","name":"Wikimedia Foundation, Inc."}}</script>',
  )
  assert.equal(extractPageMetadata(ld, 'https://example.com/a').siteName, undefined)
})

test('extractPageMetadata reports what tells a site from an article (permapress 0210)', () => {
  // permapress.xyz's head as fetched on 2026-10-17, less the description.
  const home = docOf(
    '<title>PermaPress — Publishing tools for the new internet</title>' +
      '<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32x32.png">' +
      '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">' +
      '<link rel="manifest" href="/site.webmanifest">' +
      '<meta property="og:type" content="website">' +
      '<meta property="og:title" content="PermaPress — Publishing tools for the new internet">' +
      '<meta property="og:site_name" content="PermaPress">' +
      '<meta property="og:image" content="https://permapress.xyz/og.png">',
  )
  const meta = extractPageMetadata(home, 'https://permapress.xyz/')
  assert.equal(meta.ogType, 'website')
  assert.equal(meta.datePublished, undefined)
  assert.deepEqual(meta.jsonLdTypes, [])
  assert.deepEqual(meta.icons, [{ url: 'https://permapress.xyz/apple-touch-icon.png', sizes: '180x180' }])
  assert.equal(meta.manifestUrl, 'https://permapress.xyz/site.webmanifest')
})

test('extractJsonLdTypes reads top-level, array and @graph nodes', () => {
  const doc = docOf(
    '<script type="application/ld+json">{"@type":["SoftwareApplication","Thing"]}</script>' +
      '<script type="application/ld+json">[{"@type":"Organization"}]</script>' +
      '<script type="application/ld+json">{"@graph":[{"@type":"WebSite"},{"@type":"Organization"}]}</script>' +
      '<script type="application/ld+json">not json</script>',
  )
  assert.deepEqual(extractJsonLdTypes(doc), ['SoftwareApplication', 'Thing', 'Organization', 'WebSite'])
})

test('extractDatePublished prefers article:published_time, then JSON-LD, then <time>', () => {
  const all = docOf(
    '<meta property="article:published_time" content="2025-06-03T08:00:00Z" />' +
      '<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2024-01-01"}</script>',
    '<time datetime="2023-02-02">2 Feb</time>',
  )
  assert.equal(extractDatePublished(all), '2025-06-03T08:00:00Z')
  const ld = docOf(
    '<script type="application/ld+json">{"@graph":[{"@type":"BlogPosting","datePublished":"2024-01-01"}]}</script>',
    '<time datetime="2023-02-02">2 Feb</time>',
  )
  assert.equal(extractDatePublished(ld), '2024-01-01')
  assert.equal(extractDatePublished(docOf('', '<p><time datetime="2023-02-02">2 Feb</time></p>')), '2023-02-02')
})

test('extractDatePublished skips values that are not dates', () => {
  const doc = docOf('<meta property="article:published_time" content="yesterday" />', '<time datetime="2023-02-02"></time>')
  assert.equal(extractDatePublished(doc), '2023-02-02')
  assert.equal(extractDatePublished(docOf('')), undefined)
})

test('a page with no body still reports its metadata on the failure', () => {
  const shell = `<!DOCTYPE html><html><head>
  <meta property="og:title" content="Gone Behind a Wall" />
  <meta property="og:site_name" content="Ledger" />
  <meta property="article:published_time" content="2025-06-03" />
</head><body><div id="root"></div></body></html>`
  try {
    processHtml(shell, 'https://example.com/walled')
    assert.fail('expected a failure')
  } catch (err) {
    assert.equal(err.statusCode, 422)
    assert.equal(err.metadata.title, 'Gone Behind a Wall')
    assert.equal(err.metadata.siteName, 'Ledger')
    assert.equal(err.metadata.datePublished, '2025-06-03')
  }
})

// normalizeBody remains for unit coverage of the render-time algorithm; extract no longer calls it.
test('normalizeBody strips leading title twin', () => {
  const html =
    '<h1>Hello Article</h1><p>A short dek about the piece.</p><p>Body stays.</p>'
  const out = normalizeBody({
    processedHtml: html,
    metadata: {
      title: 'Hello Article',
      summary: 'A short dek about the piece.',
    },
  })
  assert.equal(out.includes('<h1>'), false)
  assert.match(out, /Body stays/)
})

test('extractPageImages lists every image a page names, by source (permapress 0266)', () => {
  const html = `<!doctype html><html><head>
    <meta property="og:image" content="/og.png">
    <meta property="og:image:width" content="1200">
    <meta property="og:image:height" content="600">
    <meta name="twitter:image" content="https://cdn.example.com/tw.jpg">
    <link rel="apple-touch-icon" sizes="180x180" href="/apple.png">
    <link rel="fluid-icon" href="https://example.com/fluidicon.png" title="Example">
    <link rel="mask-icon" href="/mask.svg" color="#000">
    <link rel="manifest" href="/site.webmanifest">
    <script type="application/ld+json">{"@type":"ProfilePage","mainEntity":{"@type":"Person","image":{"url":"/me.jpg","width":460,"height":460}}}</script>
  </head><body><img src="/badge.png" width="64" height="64"><img src="data:image/gif;base64,R0lG"><img src="/art.jpg"></body></html>`
  const doc = new JSDOM(html).window.document
  const { images, manifestUrl } = extractPageImages(doc, 'https://example.com/someone')
  assert.deepEqual(images, [
    { url: 'https://example.com/og.png', source: 'og:image', width: 1200, height: 600 },
    { url: 'https://cdn.example.com/tw.jpg', source: 'twitter:image' },
    { url: 'https://example.com/me.jpg', source: 'json-ld', width: 460, height: 460 },
    { url: 'https://example.com/apple.png', source: 'apple-touch-icon', sizes: '180x180' },
    { url: 'https://example.com/fluidicon.png', source: 'fluid-icon' },
    { url: 'https://example.com/badge.png', source: 'body', width: 64, height: 64 },
    { url: 'https://example.com/art.jpg', source: 'body' },
  ])
  assert.equal(manifestUrl, 'https://example.com/site.webmanifest')
})

test('extract keeps a figure whose image has no caption', () => {
  // As Ghost and the fixture lay a post out: the figure sits before the text block.
  const prose = (line) => `<p>${line.repeat(12)}</p>`
  const html = `<!doctype html><html><head><title>A post</title></head><body><article class="post"><h1>A post</h1>
<p class="byline">By Ada</p><figure><img src="https://example.com/content/images/1.png" alt=""></figure>
<div class="post-content">${prose('The harbour at dawn is quiet and grey. ')}
${prose('The ledger kept every boat that left. ')}</div>
<figure><img src="https://example.com/content/images/2.png" alt="Boats"><figcaption>The fleet</figcaption></figure>
</article></body></html>`
  const { processedHtml } = processHtml(html, 'https://example.com/a-post/')
  assert.ok(processedHtml.startsWith('<figure><img src="https://example.com/content/images/1.png" alt=""></figure>'), processedHtml)
  assert.ok(
    processedHtml.endsWith('<figure><img src="https://example.com/content/images/2.png" alt="Boats"><figcaption>The fleet</figcaption></figure>'),
    processedHtml,
  )
})
