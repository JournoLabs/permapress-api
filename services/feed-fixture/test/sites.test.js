import assert from 'node:assert/strict'
import test from 'node:test'
import { buildSite, DEFAULT_SITE, normalizeSiteConfig, SITE_PROFILES } from '../src/sites.js'

const realPosts = (site) => site.posts.filter((p) => p.kind === 'post' && p.aliasOf === null)

test('profiles and defaults', () => {
  assert.deepEqual(SITE_PROFILES, ['ghost', 'substack', 'wordpress', 'plain'])
  const config = normalizeSiteConfig('ghost', {})
  assert.equal(config.posts, DEFAULT_SITE.posts)
  assert.equal(realPosts(buildSite('h', config)).length, 40)
})

test('the same config builds the same site', () => {
  const a = buildSite('h', normalizeSiteConfig('ghost', { posts: 50, seed: 7 }))
  const b = buildSite('h', normalizeSiteConfig('ghost', { posts: 50, seed: 7 }))
  assert.deepEqual(a, b)
  const c = buildSite('h', normalizeSiteConfig('ghost', { posts: 50, seed: 8 }))
  assert.notDeepEqual(a.posts.map((p) => p.title), c.posts.map((p) => p.title))
})

test('posts are newest first and span about five years', () => {
  const { posts } = buildSite('h', normalizeSiteConfig('ghost', { posts: 2000 }))
  assert.equal(posts.length, 2000)
  const first = Date.parse(posts[0].datePublished)
  const last = Date.parse(posts.at(-1).datePublished)
  assert.ok(first > last)
  assert.ok((first - last) / 86400000 > 4.5 * 365)
})

test('slugs are unique and words count the paragraphs', () => {
  const { posts } = buildSite('h', normalizeSiteConfig('plain', { posts: 300 }))
  assert.equal(new Set(posts.map((p) => p.slug)).size, posts.length)
  for (const p of posts.slice(0, 20)) {
    assert.ok(p.paragraphs.length >= 3 && p.paragraphs.length <= 12)
    assert.equal(p.words, p.paragraphs.join(' ').split(/\s+/).filter(Boolean).length)
    assert.ok(p.authors.length >= 1 && p.authors.length <= 2)
  }
})

test('defect counts are exact and stable when another defect changes', () => {
  const one = buildSite('h', normalizeSiteConfig('substack', { posts: 100, defects: { paywalled: 0.1 } }))
  const two = buildSite(
    'h',
    normalizeSiteConfig('substack', { posts: 100, defects: { paywalled: 0.1, noDate: 5 } }),
  )
  const paid = (s) => s.posts.filter((p) => p.access === 'paywalled').map((p) => p.id)
  assert.equal(paid(one).length, 10)
  assert.deepEqual(paid(one), paid(two))
  assert.equal(two.posts.filter((p) => p.datePublished === null).length, 5)
})

test('sitemap, redirect and image defects', () => {
  const site = buildSite(
    'h',
    normalizeSiteConfig('ghost', {
      posts: 40,
      defects: { missingFromSitemap: 0.25, redirects: 3, brokenImages: 2, hugeImages: 1 },
    }),
  )
  assert.equal(site.posts.filter((p) => !p.inSitemap).length, 10)
  const redirected = site.posts.filter((p) => p.redirectFrom)
  assert.equal(redirected.length, 3)
  for (const p of redirected) assert.equal(p.redirectFrom, `/old/${p.slug}`)
  const images = site.posts.flatMap((p) => p.images)
  assert.equal(images.filter((i) => i.state === 'broken').length, 2)
  assert.equal(images.filter((i) => i.state === 'huge').length, 1)
})

test('duplicateCanonical adds alias posts pointing at a real post', () => {
  const { posts } = buildSite('h', normalizeSiteConfig('ghost', { posts: 20, defects: { duplicateCanonical: 2 } }))
  const aliases = posts.filter((p) => p.aliasOf !== null)
  assert.equal(aliases.length, 2)
  assert.equal(posts.length, 22)
  for (const a of aliases) assert.ok(posts.some((p) => p.id === a.aliasOf && p.aliasOf === null))
})

test('notAPost adds pages that are not posts', () => {
  const { posts } = buildSite('h', normalizeSiteConfig('wordpress', { posts: 20, defects: { notAPost: 3 } }))
  assert.equal(posts.filter((p) => p.kind === 'not-a-post').length, 3)
  assert.equal(posts.filter((p) => p.kind === 'post').length, 20)
})

test('link-back and server defects are kept on the config', () => {
  const config = normalizeSiteConfig('plain', {
    linkBack: { url: 'https://app.permapress.xyz/@ada', on: 'footer' },
    defects: { slowMs: 50, rateLimitEvery: 4, robotsDisallow: '/private/' },
  })
  assert.deepEqual(config.linkBack, { url: 'https://app.permapress.xyz/@ada', on: 'footer' })
  assert.equal(config.defects.rateLimitEvery, 4)
  assert.equal(config.defects.robotsDisallow, '/private/')
})

test('bad configs are refused by field', () => {
  assert.throws(() => normalizeSiteConfig('medium', {}), /profile/)
  assert.throws(() => normalizeSiteConfig('ghost', { posts: 2001 }), /posts/)
  assert.throws(() => normalizeSiteConfig('ghost', { posts: 0 }), /posts/)
  assert.throws(() => normalizeSiteConfig('ghost', { defects: { paywalled: 2 } }), /paywalled/)
  assert.throws(() => normalizeSiteConfig('ghost', { defects: { nope: 1 } }), /nope/)
  assert.throws(() => normalizeSiteConfig('ghost', { linkBack: { on: 'sidebar', url: 'x' } }), /linkBack/)
})
