import assert from 'node:assert/strict'
import { describe, test } from 'node:test'
import { postUrl, renderSite } from '../src/siteRender.js'
import { buildSite, normalizeSiteConfig, SITE_PROFILES } from '../src/sites.js'

const BASE = 'https://site.test'
const DEFECTS = { paywalled: 0.2, missingFromSitemap: 0.1, robotsDisallow: '/private/' }

function site(profile, raw = {}) {
  return buildSite('site.test', normalizeSiteConfig(profile, { posts: 30, defects: DEFECTS, ...raw }))
}

function get(s, pathAndQuery) {
  const url = new URL(pathAndQuery, BASE)
  return renderSite(s, BASE, url.pathname, url.searchParams)
}

function text(s, path) {
  const res = get(s, path)
  assert.ok(res, `no route for ${path}`)
  assert.equal(res.status, 200, `${path} answered ${res.status}`)
  return String(res.body)
}

/** Every post URL a profile's discovery source lists. */
function listed(s) {
  const locs = (xml) => [...xml.matchAll(/<loc>([^<]+)<\/loc>/g)].map((m) => m[1])
  switch (s.profile) {
    case 'ghost':
      return locs(text(s, '/sitemap-posts.xml'))
    case 'wordpress': {
      const files = locs(text(s, '/wp-sitemap.xml'))
      return files.flatMap((f) => locs(text(s, new URL(f).pathname)))
    }
    case 'substack': {
      const urls = []
      for (let offset = 0; ; offset += 12) {
        const page = JSON.parse(text(s, `/api/v1/archive?sort=new&offset=${offset}&limit=12`))
        if (page.length === 0) return urls
        urls.push(...page.map((p) => p.canonical_url))
      }
    }
    default:
      return null
  }
}

const realPosts = (s) => s.posts.filter((p) => p.kind === 'post' && p.aliasOf === null)

for (const profile of SITE_PROFILES) {
  describe(profile, () => {
    const s = site(profile)
    const about = profile === 'substack' ? '/about' : '/about/'

    test('the home page links to the about page', () => {
      assert.match(text(s, '/'), new RegExp(`href="${BASE}${about}"`))
      assert.match(text(s, about), /<h1/)
    })

    test('discovery lists every post in the sitemap and none that is missing', () => {
      const urls = listed(s)
      if (profile === 'plain') {
        assert.equal(get(s, '/sitemap.xml'), null)
        return
      }
      for (const p of realPosts(s)) {
        assert.equal(urls.includes(postUrl(s, p, BASE)), p.inSitemap, `${p.slug} inSitemap=${p.inSitemap}`)
      }
    })

    test('a public post carries its canonical, date and whole body', () => {
      const p = realPosts(s).find((x) => x.access === 'public' && x.datePublished)
      const html = text(s, new URL(postUrl(s, p, BASE)).pathname)
      assert.match(html, new RegExp(`<link rel="canonical" href="${postUrl(s, p, BASE)}">`))
      const ld = JSON.parse(html.match(/<script type="application\/ld\+json">(.*?)<\/script>/s)[1])
      assert.equal(ld.datePublished, p.datePublished)
      for (const para of p.paragraphs) assert.ok(html.includes(para))
    })

    test('a paywalled post serves the teaser only', () => {
      const p = realPosts(s).find((x) => x.access === 'paywalled')
      const html = text(s, new URL(postUrl(s, p, BASE)).pathname)
      const marker = {
        ghost: 'gh-post-upgrade-cta',
        substack: 'class="paywall"',
        wordpress: 'pmpro_content_message',
        plain: null,
      }[profile]
      if (marker) assert.ok(html.includes(marker))
      assert.ok(html.includes(p.paragraphs[0]) && html.includes(p.paragraphs[1]))
      for (const para of p.paragraphs.slice(2)) assert.ok(!html.includes(para))
    })

    test('robots.txt carries the disallow', () => {
      assert.match(text(s, '/robots.txt'), /Disallow: \/private\//)
    })
  })
}

test('plain sites page their listing ten at a time', () => {
  const s = site('plain')
  const html = text(s, '/page/3/')
  const expected = realPosts(s).slice(20, 30)
  for (const p of expected) assert.ok(html.includes(postUrl(s, p, BASE)))
  assert.ok(!html.includes(postUrl(s, realPosts(s)[0], BASE)))
  assert.equal(get(s, '/page/4/').status, 404)
})

test('wordpress pages its feed and ghost serves the newest 15', () => {
  const wp = site('wordpress')
  assert.equal((text(wp, '/feed/?paged=2').match(/<item>/g) ?? []).length, 10)
  assert.equal(get(wp, '/feed/?paged=4').status, 404)
  assert.equal((text(site('ghost'), '/rss/').match(/<item>/g) ?? []).length, 15)
})

test('link-back appears on the page it names', () => {
  const url = 'https://app.permapress.xyz/@ada'
  for (const on of ['about', 'footer', 'post']) {
    const s = site('ghost', { linkBack: { url, on } })
    const newest = realPosts(s).find((p) => p.access === 'public')
    const page = { about: '/about/', footer: '/', post: new URL(postUrl(s, newest, BASE)).pathname }[on]
    assert.ok(text(s, page).includes(`href="${url}"`), on)
    // A footer is on every page; a post's link is on that post only.
    if (on === 'post') assert.ok(!text(s, '/about/').includes(`href="${url}"`), on)
  }
  const phrased = site('substack', { linkBack: { phrase: 'permapress-verify-1234', on: 'about' } })
  assert.ok(text(phrased, '/about').includes('permapress-verify-1234'))
})

test('aliases point their canonical at the original, and redirects answer 301', () => {
  const s = site('ghost', { defects: { duplicateCanonical: 1, redirects: 1 } })
  const alias = s.posts.find((p) => p.aliasOf !== null)
  const original = s.posts.find((p) => p.id === alias.aliasOf)
  const html = text(s, new URL(postUrl(s, alias, BASE)).pathname)
  assert.ok(html.includes(`<link rel="canonical" href="${postUrl(s, original, BASE)}">`))
  const moved = s.posts.find((p) => p.redirectFrom)
  const res = get(s, moved.redirectFrom)
  assert.equal(res.status, 301)
  assert.equal(res.headers.Location, postUrl(s, moved, BASE))
})

test('images: ok, broken and huge', () => {
  const s = site('ghost', { defects: { brokenImages: 1, hugeImages: 1 } })
  const images = s.posts.flatMap((p) => p.images)
  const res = (state) => get(s, `/content/images/${images.find((i) => i.state === state).id}.png`)
  assert.equal(res('ok').status, 200)
  assert.equal(res('broken').status, 404)
  assert.ok(res('huge').body.length >= 5 * 1024 * 1024)
})

test('a not-a-post page says so in its head', () => {
  const s = site('wordpress', { defects: { notAPost: 1 } })
  const page = s.posts.find((p) => p.kind === 'not-a-post')
  const html = text(s, new URL(postUrl(s, page, BASE)).pathname)
  assert.match(html, /<meta property="og:type" content="website">/)
  assert.ok(text(s, '/').includes(postUrl(s, page, BASE)))
})

test('a 2000-post site renders any route in under 200 ms', () => {
  for (const profile of SITE_PROFILES) {
    const s = buildSite('site.test', normalizeSiteConfig(profile, { posts: 2000 }))
    for (const path of ['/', '/sitemap-posts.xml', '/wp-sitemap-posts-post-20.xml', '/page/200/']) {
      const started = performance.now()
      get(s, path)
      assert.ok(performance.now() - started < 200, `${profile} ${path}`)
    }
  }
})

test('wordpress serves its REST API, paged, with totals, and names it in the head', () => {
  const s = site('wordpress', { posts: 30 })
  assert.ok(text(s, '/').includes(`<link rel="https://api.w.org/" href="${BASE}/wp-json/">`))
  const first = get(s, '/wp-json/wp/v2/posts?page=1&per_page=10')
  assert.equal(first.status, 200)
  const listedCount = realPosts(s).filter((p) => p.inSitemap).length
  assert.equal(first.headers['X-WP-Total'], String(listedCount))
  assert.equal(first.headers['X-WP-TotalPages'], String(Math.ceil(listedCount / 10)))
  const rows = JSON.parse(first.body)
  assert.equal(rows.length, 10)
  const p = realPosts(s).find((x) => x.slug === rows[0].slug)
  assert.equal(rows[0].link, postUrl(s, p, BASE))
  assert.equal(rows[0].title.rendered, p.title)
  const paid = realPosts(s).find((x) => x.access === 'paywalled' && x.inSitemap)
  const all = Array.from({ length: Math.ceil(listedCount / 10) }, (_, i) =>
    JSON.parse(get(s, `/wp-json/wp/v2/posts?page=${i + 1}&per_page=10`).body),
  ).flat()
  const paidRow = all.find((r) => r.slug === paid.slug)
  assert.ok(paidRow.content.rendered.includes('pmpro_content_message'))
  assert.ok(!paidRow.content.rendered.includes(paid.paragraphs[2]))
  assert.equal(get(s, '/wp-json/wp/v2/posts?page=99').status, 400)
  assert.equal(get(site('ghost'), '/wp-json/wp/v2/posts'), null)
})

test('a plain paywalled post renders one of the three signals', () => {
  const site = buildSite('plain.test', normalizeSiteConfig('plain', { posts: 30, defects: { paywalled: 0.3 } }))
  const paid = site.posts.filter((p) => p.access === 'paywalled')
  assert.deepEqual(
    paid.slice(0, 3).map((p) => p.accessSignal),
    ['subscribe-end', 'isAccessibleForFree', 'content-tier'],
  )
  const marks = {
    'subscribe-end': '<div class="gate"><p>Subscribe to keep reading.</p>',
    isAccessibleForFree: '"isAccessibleForFree":false',
    'content-tier': '<meta property="article:content_tier" content="locked">',
  }
  for (const post of paid) {
    const { body } = renderSite(site, 'https://plain.test', new URL(postUrl(site, post, 'https://plain.test')).pathname, new URLSearchParams())
    for (const [signal, mark] of Object.entries(marks)) {
      assert.equal(body.includes(mark), signal === post.accessSignal, `${post.slug} ${signal}`)
    }
  }
})
