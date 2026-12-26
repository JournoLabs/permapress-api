import assert from 'node:assert/strict'
import { test } from 'node:test'
import { processHtml } from '../src/extractArticle.js'
import { inspectHtml } from '../src/inspectPage.js'

const URL_ = 'https://example.com/blog/a-post/'
const prop = (key, content) => `<meta property="${key}" content="${content}">`
const name = (key, content) => `<meta name="${key}" content="${content}">`
const ld = (node) => `<script type="application/ld+json">${JSON.stringify(node)}</script>`
const BODY = `<article>${'<p>The harbour ledger was kept by hand, in ink, for ninety years.</p>'.repeat(8)}</article>`
const page = (head, body = BODY) => `<!doctype html><html><head>${head}</head><body>${body}</body></html>`

/** The page's title and image as /inspect and /extract each answer them, null for none. */
function facts(html) {
  const inspected = inspectHtml(html, URL_)
  const { metadata } = processHtml(html, URL_)
  return {
    inspect: { title: inspected.title ?? null, image: inspected.featureImageUrl ?? null },
    extract: { title: metadata.title ?? null, image: metadata.featuredImageUrl ?? null },
  }
}

function bothSay(field, cases) {
  for (const [label, html, want] of cases) {
    const { inspect, extract } = facts(html)
    assert.equal(inspect[field], want, `/inspect: ${label}`)
    assert.equal(extract[field], want, `/extract: ${label}`)
  }
}

const OG = prop('og:title', 'From og')
const TWITTER = name('twitter:title', 'From twitter')
const HEADLINE = ld({ '@type': 'Article', headline: 'From JSON-LD' })
const TITLE = '<title>From title</title>'
const H1 = '<h1>From\n  h1</h1><h1>Another</h1>'

test('/inspect and /extract read the title in one order', () => {
  bothSay('title', [
    ['og:title first', page(TITLE + HEADLINE + TWITTER + OG, H1 + BODY), 'From og'],
    ['then twitter:title', page(TITLE + HEADLINE + TWITTER, H1 + BODY), 'From twitter'],
    ['then the JSON-LD headline', page(TITLE + HEADLINE, H1 + BODY), 'From JSON-LD'],
    ['then <title>', page(TITLE, H1 + BODY), 'From title'],
    ['then the first h1', page('', H1 + BODY), 'From h1'],
    ['og:title as a name', page(TITLE + name('og:title', 'From og')), 'From og'],
    ['twitter:title as a property', page(TITLE + prop('twitter:title', 'From twitter')), 'From twitter'],
  ])
})

const OG_IMAGE = prop('og:image', '/og.png')
const NARROW = OG_IMAGE + prop('og:image:width', '120')
const TWITTER_IMAGE = name('twitter:image', '/twitter.png')
const ldImage = (image, type = 'Article') => ld({ '@type': type, datePublished: '2024-01-01', image })
const at = (path) => `https://example.com${path}`

test('/inspect and /extract read the image in one order', () => {
  bothSay('image', [
    ['og:image first', page(ldImage('/ld.png') + TWITTER_IMAGE + OG_IMAGE), at('/og.png')],
    ['one 200 px wide', page(OG_IMAGE + prop('og:image:width', '200') + TWITTER_IMAGE), at('/og.png')],
    ['then twitter:image', page(ldImage('/ld.png') + TWITTER_IMAGE), at('/twitter.png')],
    ['then a JSON-LD string', page(ldImage('/ld.png')), at('/ld.png')],
    ['a JSON-LD object', page(ldImage({ '@type': 'ImageObject', url: '/ld.png' })), at('/ld.png')],
    ['the first in a JSON-LD array', page(ldImage([{ url: '/ld.png' }, '/2.png'])), at('/ld.png')],
    ['none', page(''), null],
  ])
})

test('an og:image marked narrower than 200 px is skipped in both', () => {
  bothSay('image', [
    ['for twitter:image', page(NARROW + TWITTER_IMAGE), at('/twitter.png')],
    ['for JSON-LD', page(NARROW + ldImage('/ld.png')), at('/ld.png')],
    ['for nothing', page(NARROW), null],
  ])
})

test('an image address that is not a URL is passed over', () => {
  bothSay('image', [
    ['for the next', page(prop('og:image', 'http://[bad') + TWITTER_IMAGE), at('/twitter.png')],
    ['for nothing', page(prop('og:image', 'http://[bad')), null],
  ])
})

test('both know the same six post types', () => {
  for (const type of [
    'Article',
    'BlogPosting',
    'NewsArticle',
    'Report',
    'ScholarlyArticle',
    'SocialMediaPosting',
  ]) {
    const other = { '@type': 'WebPage', headline: 'The page', datePublished: '2020-01-01' }
    const html = page(TITLE + ld([other, { '@type': type, headline: type }]))
    bothSay('title', [[type, html, type]])
    assert.equal(inspectHtml(html, URL_).isPost, true, type)
  }
})

test('without a post type, both read the first JSON-LD node that dates itself', () => {
  const html = page(TITLE + ld({ '@type': 'WebPage' }) + ldImage('/ld.png', 'WebPage'))
  bothSay('image', [['a dated WebPage', html, at('/ld.png')]])
})

test("the date orders differ on purpose, and /extract reads only a post type's date", () => {
  const time = `<time datetime="2022-02-02">x</time>${BODY}`
  const dated = (type) => ld({ '@type': type, datePublished: '2024-01-01' })
  const dates = (html) => [
    inspectHtml(html, URL_).datePublished,
    processHtml(html, URL_).metadata.datePublished,
  ]
  const meta = prop('article:published_time', '2023-01-01')
  assert.deepEqual(dates(page(meta + dated('Article'))), ['2024-01-01', '2023-01-01'])
  assert.deepEqual(dates(page(dated('WebPage'), time)), ['2024-01-01', '2022-02-02'])
})
