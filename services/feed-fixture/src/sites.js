/**
 * Generated websites for archive migration (permapress archive migration design, "Site
 * fixture"). A site is a small config; every post, date, body and defect placement is derived
 * from it by a seeded PRNG, so only the config is stored and the truth is rebuilt on each read.
 */
import { mockAuthor } from './store.js'

export const SITE_PROFILES = ['ghost', 'substack', 'wordpress', 'plain']
export const MAX_SITE_POSTS = 2000
export const DEFAULT_SITE = { posts: 40, seed: 1, authors: 3, defects: {}, linkBack: null }

const FRACTION_DEFECTS = ['paywalled', 'missingFromSitemap']
const COUNT_DEFECTS = ['duplicateCanonical', 'redirects', 'brokenImages', 'hugeImages', 'noDate', 'notAPost']
const NUMBER_DEFECTS = ['slowMs', 'rateLimitEvery']
const DEFECT_KEYS = [...FRACTION_DEFECTS, ...COUNT_DEFECTS, ...NUMBER_DEFECTS, 'robotsDisallow']
const LINK_BACK_ON = ['about', 'footer', 'post']

const NEWEST = Date.parse('2026-11-30T09:00:00Z')
const HOUR = 60 * 60 * 1000
const SPAN = 5 * 365 * 24 * HOUR

const WORDS = [
  'archive', 'harbour', 'ledger', 'county', 'council', 'river', 'budget', 'school', 'market', 'winter',
  'transit', 'library', 'garden', 'court', 'mayor', 'festival', 'bridge', 'election', 'housing', 'water',
  'season', 'record', 'letter', 'island', 'factory', 'theatre', 'museum', 'station', 'clinic', 'harvest',
  'quarry', 'ferry', 'orchard', 'parish', 'tenant', 'signal', 'meadow', 'tunnel', 'gallery', 'reservoir',
]
const FILLER = ['the', 'a', 'of', 'and', 'in', 'on', 'for', 'with', 'after', 'before', 'near', 'about']

/** Seeded PRNG: same seed, same sequence. */
export function mulberry32(seed) {
  let a = seed >>> 0
  return function next() {
    a = (a + 0x6d2b79f5) >>> 0
    let t = a
    t = Math.imul(t ^ (t >>> 15), t | 1)
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61)
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

function invalid(message) {
  const err = new Error(message)
  err.statusCode = 400
  return err
}

function wholeNumber(value, field, min, max) {
  const n = Number(value)
  if (!Number.isInteger(n) || n < min || n > max) throw invalid(`${field} is a whole number from ${min} to ${max}.`)
  return n
}

/** Checks a site config and fills defaults. Throws, naming the field, on anything it can't use. */
export function normalizeSiteConfig(profile, raw = {}) {
  if (!SITE_PROFILES.includes(profile)) throw invalid(`profile is one of: ${SITE_PROFILES.join(', ')}`)
  const posts = wholeNumber(raw.posts ?? DEFAULT_SITE.posts, 'posts', 1, MAX_SITE_POSTS)
  const seed = wholeNumber(raw.seed ?? DEFAULT_SITE.seed, 'seed', 0, 2 ** 31 - 1)
  const authors = wholeNumber(raw.authors ?? DEFAULT_SITE.authors, 'authors', 1, 50)

  const defects = {}
  for (const [key, value] of Object.entries(raw.defects ?? {})) {
    if (!DEFECT_KEYS.includes(key)) throw invalid(`${key} is not a defect. One of: ${DEFECT_KEYS.join(', ')}`)
    if (value === null || value === undefined) continue
    if (FRACTION_DEFECTS.includes(key)) {
      const n = Number(value)
      if (!(n >= 0 && n <= 1)) throw invalid(`${key} is a fraction from 0 to 1.`)
      defects[key] = n
    } else if (COUNT_DEFECTS.includes(key)) {
      defects[key] = wholeNumber(value, key, 0, MAX_SITE_POSTS)
    } else if (NUMBER_DEFECTS.includes(key)) {
      defects[key] = wholeNumber(value, key, 0, 60000)
    } else {
      if (typeof value !== 'string' || !value.startsWith('/')) throw invalid('robotsDisallow is a path starting with /.')
      defects[key] = value
    }
  }

  let linkBack = null
  if (raw.linkBack) {
    const { url, phrase, on = 'about' } = raw.linkBack
    if (!LINK_BACK_ON.includes(on)) throw invalid(`linkBack.on is one of: ${LINK_BACK_ON.join(', ')}`)
    if (typeof url !== 'string' && typeof phrase !== 'string') throw invalid('linkBack needs a url or a phrase.')
    linkBack = {
      ...(typeof url === 'string' ? { url } : {}),
      ...(typeof phrase === 'string' ? { phrase } : {}),
      on,
    }
  }
  return { profile, posts, seed, authors, defects, linkBack }
}

function pick(list, random) {
  return list[Math.floor(random() * list.length)]
}

function sentence(random) {
  const n = 8 + Math.floor(random() * 10)
  const words = []
  for (let i = 0; i < n; i++) words.push(i % 3 === 1 ? pick(FILLER, random) : pick(WORDS, random))
  words[0] = words[0][0].toUpperCase() + words[0].slice(1)
  return `${words.join(' ')}.`
}

function paragraph(random) {
  const n = 2 + Math.floor(random() * 4)
  return Array.from({ length: n }, () => sentence(random)).join(' ')
}

function titleFor(random) {
  const n = 3 + Math.floor(random() * 4)
  const words = Array.from({ length: n }, (_, i) => (i % 2 === 1 && i < n - 1 ? pick(FILLER, random) : pick(WORDS, random)))
  return words.map((w, i) => (i === 0 ? w[0].toUpperCase() + w.slice(1) : w)).join(' ')
}

function slugify(title) {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
}

/** The first `k` of `items` after a shuffle seeded for this defect alone. */
function chooseFor(config, defectIndex, items, k) {
  const random = mulberry32(config.seed * 1000 + defectIndex)
  const shuffled = [...items]
  for (let i = shuffled.length - 1; i > 0; i--) {
    const j = Math.floor(random() * (i + 1))
    ;[shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]]
  }
  return shuffled.slice(0, Math.min(k, shuffled.length))
}

/** Every post of a site, newest first, with its defects placed. */
export function buildSite(host, config) {
  const random = mulberry32(config.seed)
  const gap = Math.max(HOUR, Math.floor(SPAN / config.posts))
  const slugs = new Set()
  let imageId = 0
  const posts = []
  for (let i = 0; i < config.posts; i++) {
    const title = titleFor(random)
    let slug = slugify(title)
    for (let n = 2; slugs.has(slug); n++) slug = `${slugify(title)}-${n}`
    slugs.add(slug)
    const paragraphs = Array.from({ length: 3 + Math.floor(random() * 10) }, () => paragraph(random))
    const first = Math.floor(random() * config.authors)
    const authors = [mockAuthor(first).name]
    if (config.authors > 1 && random() < 0.1) authors.push(mockAuthor((first + 1) % config.authors).name)
    const images = Array.from({ length: Math.floor(random() * 3) }, () => ({ id: ++imageId, state: 'ok' }))
    posts.push({
      id: i + 1,
      slug,
      title,
      datePublished: new Date(NEWEST - i * gap).toISOString(),
      authors,
      access: 'public',
      kind: 'post',
      paragraphs,
      words: paragraphs.join(' ').split(/\s+/).filter(Boolean).length,
      images,
      inSitemap: true,
      aliasOf: null,
      redirectFrom: null,
    })
  }

  const d = config.defects
  const count = (fraction) => Math.round((fraction ?? 0) * posts.length)
  for (const p of chooseFor(config, 1, posts, count(d.paywalled))) p.access = 'paywalled'
  if (config.profile === 'plain') {
    // Which signal marks it, rotating in post order (siteRender draws it).
    const signals = ['subscribe-end', 'isAccessibleForFree', 'content-tier']
    posts.filter((p) => p.access === 'paywalled').forEach((p, i) => (p.accessSignal = signals[i % 3]))
  }
  for (const p of chooseFor(config, 2, posts, count(d.missingFromSitemap))) p.inSitemap = false
  for (const p of chooseFor(config, 3, posts, d.noDate ?? 0)) p.datePublished = null
  for (const p of chooseFor(config, 4, posts, d.redirects ?? 0)) p.redirectFrom = `/old/${p.slug}`
  const allImages = posts.flatMap((p) => p.images)
  const broken = chooseFor(config, 5, allImages, d.brokenImages ?? 0)
  for (const img of broken) img.state = 'broken'
  const unbroken = allImages.filter((img) => img.state === 'ok')
  for (const img of chooseFor(config, 6, unbroken, d.hugeImages ?? 0)) img.state = 'huge'

  let nextId = posts.length + 1
  const originals = chooseFor(config, 7, posts, d.duplicateCanonical ?? 0)
  for (const original of originals) {
    posts.push({ ...original, id: nextId++, slug: `${original.slug}-copy`, aliasOf: original.id, redirectFrom: null })
  }
  const pageRandom = mulberry32(config.seed * 1000 + 8)
  for (let i = 0; i < (d.notAPost ?? 0); i++) {
    const word = WORDS[i % WORDS.length]
    const paragraphs = [paragraph(pageRandom)]
    posts.push({
      id: nextId++,
      slug: `topics-${word}-${i + 1}`,
      title: `Everything about ${word}`,
      datePublished: null,
      authors: [],
      access: 'public',
      kind: 'not-a-post',
      paragraphs,
      words: paragraphs[0].split(/\s+/).length,
      images: [],
      inSitemap: true,
      aliasOf: null,
      redirectFrom: null,
    })
  }
  return { host, profile: config.profile, config, posts }
}
