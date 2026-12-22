/**
 * Pages of a generated site (sites.js), shaped like the platform its profile names: URLs,
 * sitemaps, archive API, feed paging, generator signs and paywall markup.
 */
import { escapeXml, pngFor } from './render.js'

const HUGE_IMAGE_BYTES = 5 * 1024 * 1024
const PAGE_SIZE = 10
const SITEMAP_FILE_SIZE = 100
const FEED_SIZE = { ghost: 15, substack: 20, wordpress: PAGE_SIZE, plain: PAGE_SIZE }
const FEED_PATH = { ghost: '/rss/', substack: '/feed', wordpress: '/feed/', plain: '/feed.xml' }
const ABOUT_PATH = { ghost: '/about/', substack: '/about', wordpress: '/about/', plain: '/about/' }
const SITE_NAME = { ghost: 'Ghost Fixture', substack: 'Substack Fixture', wordpress: 'WordPress Fixture', plain: 'Plain Fixture' }

const HEAD_SIGN = {
  ghost: '<meta name="generator" content="Ghost 5.96">',
  substack: '<link rel="preconnect" href="https://substackcdn.com">',
  wordpress: '<meta name="generator" content="WordPress 6.7">',
  plain: '',
}

const PAYWALL = {
  ghost: '<aside class="gh-post-upgrade-cta"><h2>This post is for paying subscribers only</h2><a href="#/portal/signup">Subscribe now</a></aside>',
  substack: '<div class="paywall"><h2>This post is for paid subscribers</h2><a href="/subscribe">Subscribe</a></div>',
  wordpress: '<div class="pmpro_content_message">This content is for members only. <a href="/membership-account/">Join now</a></div>',
  // A plain site has no platform marker: one of three signals real sites carry, by post.
  plain: '<div class="gate"><p>Subscribe to keep reading.</p><a href="/subscribe/">Subscribe</a></div>',
}

const ok = (contentType, body, extra = {}) => ({ status: 200, headers: { 'Content-Type': contentType, ...extra }, body })
const html = (body) => ok('text/html; charset=utf-8', body)
const xml = (body) => ok('application/xml; charset=utf-8', body)
const notFound = () => ({ status: 404, headers: { 'Content-Type': 'text/plain; charset=utf-8' }, body: 'Not found' })

function postPath(site, post) {
  switch (site.profile) {
    case 'ghost':
      return `/${post.slug}/`
    case 'substack':
      return `/p/${post.slug}`
    case 'wordpress': {
      if (!post.datePublished) return `/${post.slug}/`
      const d = new Date(post.datePublished)
      return `/${d.getUTCFullYear()}/${String(d.getUTCMonth() + 1).padStart(2, '0')}/${post.slug}/`
    }
    default:
      return `/posts/${post.slug}.html`
  }
}

/** The address a post is served at. */
export function postUrl(site, post, baseUrl) {
  return `${baseUrl}${postPath(site, post)}`
}

const realPosts = (site) => site.posts.filter((p) => p.kind === 'post' && p.aliasOf === null)
const extraPages = (site) => site.posts.filter((p) => p.kind !== 'post' || p.aliasOf !== null)
const sitemapPosts = (site) => site.posts.filter((p) => p.inSitemap)

/** The page that carries the link back, when the config asks for one. */
function linkBackOn(site, page, post) {
  const lb = site.config.linkBack
  if (!lb || lb.on !== page) return ''
  if (page === 'post' && post !== realPosts(site).find((p) => p.access === 'public')) return ''
  const parts = []
  if (lb.url) parts.push(`<a href="${escapeXml(lb.url)}">PermaPress</a>`)
  if (lb.phrase) parts.push(`<span>${escapeXml(lb.phrase)}</span>`)
  return `<p class="link-back">${parts.join(' ')}</p>`
}

function page(site, baseUrl, { title, head = '', body }) {
  const nav = `<nav><a href="${baseUrl}/">Home</a> <a href="${baseUrl}${ABOUT_PATH[site.profile]}">About</a></nav>`
  const footer = `<footer><p>${escapeXml(SITE_NAME[site.profile])}</p>${linkBackOn(site, 'footer')}</footer>`
  const api = site.profile === 'wordpress' ? `<link rel="https://api.w.org/" href="${baseUrl}/wp-json/">` : ''
  const feedLink = `<link rel="alternate" type="application/rss+xml" title="${escapeXml(SITE_NAME[site.profile])}" href="${baseUrl}${FEED_PATH[site.profile]}">`
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>${escapeXml(title)}</title>${HEAD_SIGN[site.profile]}${api}${feedLink}${head}</head>
<body>${nav}<main>${body}</main>${footer}</body></html>`
}

function links(site, baseUrl, posts) {
  return `<ul>${posts.map((p) => `<li><a href="${postUrl(site, p, baseUrl)}">${escapeXml(p.title)}</a></li>`).join('')}</ul>`
}

function home(site, baseUrl, pageNumber) {
  const posts = realPosts(site)
  const pages = Math.ceil(posts.length / PAGE_SIZE)
  if (pageNumber < 1 || pageNumber > pages) return notFound()
  const slice = posts.slice((pageNumber - 1) * PAGE_SIZE, pageNumber * PAGE_SIZE)
  const older = pageNumber < pages ? `<a rel="next" href="${baseUrl}/page/${pageNumber + 1}/">Older posts</a>` : ''
  const more = pageNumber === 1 && extraPages(site).length ? `<section class="more">${links(site, baseUrl, extraPages(site))}</section>` : ''
  return html(page(site, baseUrl, { title: SITE_NAME[site.profile], body: `${links(site, baseUrl, slice)}${older}${more}` }))
}

function about(site, baseUrl) {
  return html(page(site, baseUrl, {
    title: `About ${SITE_NAME[site.profile]}`,
    body: `<h1>About</h1><p>A generated site for testing archive migration.</p>${linkBackOn(site, 'about')}`,
  }))
}

function postPage(site, baseUrl, post) {
  const canonicalOf = post.aliasOf === null ? post : site.posts.find((p) => p.id === post.aliasOf)
  const canonical = postUrl(site, canonicalOf, baseUrl)
  const isPost = post.kind === 'post'
  const ld = {
    '@context': 'https://schema.org',
    '@type': isPost ? 'Article' : 'WebPage',
    headline: post.title,
    ...(post.datePublished ? { datePublished: post.datePublished } : {}),
    ...(post.authors.length ? { author: post.authors.map((name) => ({ '@type': 'Person', name })) } : {}),
    ...(post.accessSignal === 'isAccessibleForFree' ? { isAccessibleForFree: false } : {}),
  }
  const head = [
    `<link rel="canonical" href="${canonical}">`,
    `<meta property="og:title" content="${escapeXml(post.title)}">`,
    `<meta property="og:type" content="${isPost ? 'article' : 'website'}">`,
    post.datePublished ? `<meta property="article:published_time" content="${post.datePublished}">` : '',
    `<script type="application/ld+json">${JSON.stringify(ld).replaceAll('<', '\\u003c')}</script>`,
    post.accessSignal === 'content-tier' ? '<meta property="article:content_tier" content="locked">' : '',
  ].join('')
  const paid = post.access === 'paywalled'
  const shown = paid ? post.paragraphs.slice(0, 2) : post.paragraphs
  const byline = post.authors.length ? `<p class="byline">By ${post.authors.map(escapeXml).join(' and ')}</p>` : ''
  const time = post.datePublished ? `<time datetime="${post.datePublished}">${post.datePublished.slice(0, 10)}</time>` : ''
  const images = post.images.map((img) => `<figure><img src="${baseUrl}/content/images/${img.id}.png" alt=""></figure>`).join('')
  // A plain site's gate sits in the text, where a theme without a platform puts it.
  const gate = paid && site.profile === 'plain' && post.accessSignal === 'subscribe-end' ? PAYWALL.plain : ''
  const articleClass = site.profile === 'ghost' ? (paid ? 'post tag-paid post-access-paid' : 'post post-access-public') : 'post'
  const body = `<article class="${articleClass}"><h1>${escapeXml(post.title)}</h1>${byline}${time}${images}
<div class="post-content">${shown.map((p) => `<p>${escapeXml(p)}</p>`).join('\n')}${gate}</div>${paid && site.profile !== 'plain' ? PAYWALL[site.profile] : ''}</article>${linkBackOn(site, 'post', post)}`
  return html(page(site, baseUrl, { title: post.title, head, body }))
}

function urlset(site, baseUrl, posts) {
  const urls = posts.map((p) => `<url><loc>${postUrl(site, p, baseUrl)}</loc></url>`).join('')
  return xml(`<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">${urls}</urlset>`)
}

function sitemapIndex(locs) {
  const entries = locs.map((loc) => `<sitemap><loc>${loc}</loc></sitemap>`).join('')
  return xml(`<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">${entries}</sitemapindex>`)
}

function feed(site, baseUrl, posts) {
  const items = posts.map((p) => {
    const body = (p.access === 'paywalled' ? p.paragraphs.slice(0, 2) : p.paragraphs).map((x) => `<p>${escapeXml(x)}</p>`).join('')
    return `<item><title>${escapeXml(p.title)}</title><link>${postUrl(site, p, baseUrl)}</link><guid isPermaLink="true">${postUrl(site, p, baseUrl)}</guid>${
      p.datePublished ? `<pubDate>${new Date(p.datePublished).toUTCString()}</pubDate>` : ''
    }${p.authors.map((a) => `<dc:creator>${escapeXml(a)}</dc:creator>`).join('')}<content:encoded>${escapeXml(body)}</content:encoded></item>`
  })
  return ok(
    'application/rss+xml; charset=utf-8',
    `<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>${escapeXml(SITE_NAME[site.profile])}</title><link>${baseUrl}/</link>${items.join('')}</channel></rss>`,
  )
}

function robots(site, baseUrl) {
  const lines = ['User-agent: *', 'Allow: /']
  if (site.config.defects.robotsDisallow) lines.push(`Disallow: ${site.config.defects.robotsDisallow}`)
  const sitemap = { ghost: '/sitemap.xml', substack: '/sitemap.xml', wordpress: '/wp-sitemap.xml' }[site.profile]
  if (sitemap) lines.push('', `Sitemap: ${baseUrl}${sitemap}`)
  return ok('text/plain; charset=utf-8', `${lines.join('\n')}\n`)
}

function image(site, id) {
  const img = site.posts.flatMap((p) => p.images).find((i) => i.id === id)
  if (!img || img.state === 'broken') return notFound()
  const png = pngFor(id)
  // Bytes after IEND are ignored by decoders; they make the download huge.
  const body = img.state === 'huge' ? Buffer.concat([png, Buffer.alloc(HUGE_IMAGE_BYTES)]) : png
  return ok('image/png', body)
}

function substackArchive(site, baseUrl, query) {
  const offset = Math.max(0, Number(query.get('offset') ?? 0) || 0)
  const limit = Math.min(50, Math.max(1, Number(query.get('limit') ?? 12) || 12))
  const posts = realPosts(site).filter((p) => p.inSitemap).slice(offset, offset + limit)
  const rows = posts.map((p) => ({
    id: p.id,
    title: p.title,
    slug: p.slug,
    post_date: p.datePublished,
    canonical_url: postUrl(site, p, baseUrl),
    audience: p.access === 'paywalled' ? 'only_paid' : 'everyone',
    subtitle: p.paragraphs[0].slice(0, 80),
  }))
  return ok('application/json; charset=utf-8', JSON.stringify(rows))
}

/** WordPress's REST API: `/wp-json/wp/v2/posts?page=N&per_page=M`, totals in headers. */
function wordpressPosts(site, baseUrl, query) {
  const perPage = Math.min(100, Math.max(1, Number(query.get('per_page') ?? 10) || 10))
  const pageNumber = Math.max(1, Number(query.get('page') ?? 1) || 1)
  const posts = realPosts(site).filter((p) => p.inSitemap)
  const totalPages = Math.max(1, Math.ceil(posts.length / perPage))
  if (pageNumber > totalPages) {
    return {
      status: 400,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
      body: JSON.stringify({ code: 'rest_post_invalid_page_number', message: 'The page number requested is larger than the number of pages available.' }),
    }
  }
  const rows = posts.slice((pageNumber - 1) * perPage, pageNumber * perPage).map((p) => {
    const paid = p.access === 'paywalled'
    const shown = (paid ? p.paragraphs.slice(0, 2) : p.paragraphs).map((x) => `<p>${escapeXml(x)}</p>`).join('\n')
    return {
      id: p.id,
      date_gmt: p.datePublished ? p.datePublished.slice(0, 19) : null,
      slug: p.slug,
      link: postUrl(site, p, baseUrl),
      title: { rendered: p.title },
      content: { rendered: `${shown}${paid ? PAYWALL.wordpress : ''}`, protected: false },
      excerpt: { rendered: `<p>${escapeXml(p.paragraphs[0].slice(0, 120))}</p>` },
    }
  })
  return ok('application/json; charset=utf-8', JSON.stringify(rows), {
    'X-WP-Total': String(posts.length),
    'X-WP-TotalPages': String(totalPages),
  })
}

function profileRoute(site, baseUrl, path, query) {
  const posts = realPosts(site)
  switch (site.profile) {
    case 'ghost':
      if (path === '/sitemap.xml') return sitemapIndex([`${baseUrl}/sitemap-posts.xml`])
      if (path === '/sitemap-posts.xml') return urlset(site, baseUrl, sitemapPosts(site))
      return null
    case 'substack':
      if (path === '/sitemap.xml') return urlset(site, baseUrl, sitemapPosts(site))
      if (path === '/api/v1/archive') return substackArchive(site, baseUrl, query)
      if (path === '/archive') return html(page(site, baseUrl, { title: 'Archive', body: links(site, baseUrl, posts.slice(0, 12)) }))
      return null
    case 'wordpress': {
      const files = Math.max(1, Math.ceil(sitemapPosts(site).length / SITEMAP_FILE_SIZE))
      if (path === '/wp-json/wp/v2/posts') return wordpressPosts(site, baseUrl, query)
      if (path === '/wp-sitemap.xml') {
        return sitemapIndex(Array.from({ length: files }, (_, i) => `${baseUrl}/wp-sitemap-posts-post-${i + 1}.xml`))
      }
      const m = path.match(/^\/wp-sitemap-posts-post-(\d+)\.xml$/)
      if (m) {
        const n = Number(m[1])
        if (n < 1 || n > files) return notFound()
        return urlset(site, baseUrl, sitemapPosts(site).slice((n - 1) * SITEMAP_FILE_SIZE, n * SITEMAP_FILE_SIZE))
      }
      return null
    }
    default:
      return null
  }
}

/**
 * The response for `path` on `site`, or null when the path is not one of the site's routes.
 * `query` is the request's URLSearchParams.
 */
export function renderSite(site, baseUrl, path, query) {
  if (path === '/') return home(site, baseUrl, 1)
  const pageMatch = path.match(/^\/page\/(\d+)\/?$/)
  if (pageMatch) return home(site, baseUrl, Number(pageMatch[1]))
  if (path === ABOUT_PATH[site.profile]) return about(site, baseUrl)
  if (path === '/robots.txt') return robots(site, baseUrl)
  const imageMatch = path.match(/^\/content\/images\/(\d+)\.png$/)
  if (imageMatch) return image(site, Number(imageMatch[1]))

  if (path === FEED_PATH[site.profile]) {
    const size = FEED_SIZE[site.profile]
    const posts = realPosts(site)
    if (site.profile !== 'wordpress') return feed(site, baseUrl, posts.slice(0, size))
    const paged = Math.max(1, Number(query.get('paged') ?? 1) || 1)
    const slice = posts.slice((paged - 1) * size, paged * size)
    return slice.length ? feed(site, baseUrl, slice) : notFound()
  }

  const special = profileRoute(site, baseUrl, path, query)
  if (special) return special

  for (const post of site.posts) {
    if (post.redirectFrom === path) {
      return { status: 301, headers: { Location: postUrl(site, post, baseUrl) }, body: '' }
    }
    if (postPath(site, post) === path) return postPage(site, baseUrl, post)
  }
  return null
}
