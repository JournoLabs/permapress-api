/**
 * Feed state for the local Auto-publish fixture. Every feed starts with three
 * items, so Turn on always has something it must not seal (0149).
 */
import { randomBytes } from 'node:crypto'
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import { normalizeSiteConfig } from './sites.js'

export const SEED_ITEM_COUNT = 3
export const PRESETS = ['complete', 'no-body', 'image', 'link-only', 'no-guid']
export const FEED_NAME_RE = /^[a-z0-9][a-z0-9-]{0,39}$/

export const AUTHOR_LIMIT = 50
export const PER_ITEM = ['one', 'many']
export const BYLINES = ['repeat', 'joined']
export const DEFAULT_AUTHOR = { name: 'Fixture Author' }

const OVERRIDABLE = ['title', 'category', 'description', 'html', 'guid', 'pubDate']

const FIRST_NAMES = [
  'Ada', 'Bram', 'Cleo', 'Dario', 'Edith', 'Femi', 'Greta', 'Hugo', 'Ines', 'Jonas',
  'Kaia', 'Lior', 'Mina', 'Nils', 'Odette', 'Pavel', 'Quinn', 'Rosa', 'Soren', 'Tamsin',
]
const LAST_NAMES = [
  'Achterberg', 'Brightwell', 'Castellano', 'Dunmore', 'Eskildsen', 'Fairweather', 'Galloway',
  'Halvorsen', 'Ilves', 'Jardine', 'Kowalczyk', 'Lindqvist', 'Marchetti', 'Novak', 'Okonkwo',
  'Petrakis', 'Quennell', 'Rasmussen', 'Sandoval', 'Thornbury',
]

/**
 * Mock author `index`: the same index is always the same person, so a pool keeps its names
 * across resets and restarts. Unique for the first 400 indexes.
 */
export function mockAuthor(index) {
  const first = FIRST_NAMES[index % FIRST_NAMES.length]
  const last = LAST_NAMES[(index * 7 + Math.floor(index / FIRST_NAMES.length)) % LAST_NAMES.length]
  const slug = `${first}-${last}`.toLowerCase()
  return {
    name: `${first} ${last}`,
    email: `${slug.replace('-', '.')}@example.com`,
    uri: `https://example.com/authors/${slug}`,
  }
}

/** Strings or `{ name, email?, uri? }` objects → author objects; `null` → none. */
function normalizeAuthors(value) {
  if (value === null) return []
  const list = Array.isArray(value) ? value : [value]
  return list
    .map((a) => (typeof a === 'string' ? { name: a } : a))
    .filter((a) => a && typeof a.name === 'string' && a.name.trim())
    .map(({ name, email, uri }) => ({
      name: name.trim(),
      ...(typeof email === 'string' && email ? { email } : {}),
      ...(typeof uri === 'string' && uri ? { uri } : {}),
    }))
}

/** An item's authors. Items saved before `authors` existed carry one `author` string. */
export function authorsOf(item) {
  if (Array.isArray(item.authors)) return item.authors
  return item.author ? [{ name: item.author }] : []
}

/** `one`: one author from the pool. `many`: 2 to `maxPerItem` different ones. */
function pickAuthors(authorship, random) {
  if (!authorship) return [DEFAULT_AUTHOR]
  const pool = [...authorship.pool]
  if (pool.length === 0) return []
  const most = Math.min(authorship.maxPerItem, pool.length)
  const n = authorship.perItem === 'one' || most < 2 ? 1 : 2 + Math.floor(random() * (most - 1))
  const picked = []
  for (let i = 0; i < n; i++) picked.push(pool.splice(Math.floor(random() * pool.length), 1)[0])
  return picked
}

function applyAuthorOverrides(item, overrides) {
  if (overrides.authors !== undefined) item.authors = normalizeAuthors(overrides.authors)
  else if (overrides.author !== undefined) item.authors = normalizeAuthors(overrides.author)
  delete item.author
}

/** `{ count, perItem?, maxPerItem?, byline? }` → feed authorship; `{}` or no count → none. */
function buildAuthorship(settings = {}) {
  if (settings.count === undefined || settings.count === null) return null
  const count = Number(settings.count)
  const maxPerItem = Number(settings.maxPerItem ?? 3)
  const perItem = settings.perItem ?? 'one'
  const byline = settings.byline ?? 'repeat'
  const fail = (message) => {
    const err = new Error(message)
    err.statusCode = 400
    throw err
  }
  if (!Number.isInteger(count) || count < 0 || count > AUTHOR_LIMIT) fail(`count is 0 to ${AUTHOR_LIMIT}.`)
  if (!Number.isInteger(maxPerItem) || maxPerItem < 2) fail('maxPerItem is at least 2.')
  if (!PER_ITEM.includes(perItem)) fail(`perItem is one of: ${PER_ITEM.join(', ')}`)
  if (!BYLINES.includes(byline)) fail(`byline is one of: ${BYLINES.join(', ')}`)
  return { count, perItem, maxPerItem, byline, pool: Array.from({ length: count }, (_, i) => mockAuthor(i)) }
}

function nonce() {
  return randomBytes(3).toString('hex')
}

function timeOfDay(date) {
  return date.toISOString().slice(11, 19)
}

function paragraphs(title, seq) {
  return [
    `<p>This is fixture item ${seq}, written by the local feed so Auto-publish has something to read. Its title is “${title}”.</p>`,
    '<p>A second paragraph, so the body is more than a teaser and an extract has something to keep.</p>',
  ].join('\n')
}

/**
 * @param {object} feed
 * @param {string} preset
 * @param {Record<string, unknown>} overrides
 * @param {Date} now
 * @param {() => number} [random]
 */
export function buildItem(feed, preset, overrides, now, random = Math.random) {
  if (!PRESETS.includes(preset)) {
    const err = new Error(`Unknown preset "${preset}". One of: ${PRESETS.join(', ')}`)
    err.statusCode = 400
    throw err
  }
  const seq = feed.nextSeq
  const title = `Fixture ${seq} · ${timeOfDay(now)}`
  const item = {
    id: seq,
    preset,
    guid: `urn:permapress-fixture:${feed.name}:${feed.nonce}:${seq}`,
    title,
    pubDate: now.toISOString(),
    authors: pickAuthors(feed.authorship, random),
    category: 'news',
    description: `Fixture item ${seq}, in one line.`,
    html: paragraphs(title, seq),
    enclosure: false,
  }
  if (preset === 'no-body') item.html = null
  if (preset === 'image') item.enclosure = true
  if (preset === 'link-only') {
    item.html = null
    item.description = null
    item.authors = []
    item.category = null
  }
  if (preset === 'no-guid') item.guid = null
  for (const key of OVERRIDABLE) {
    if (overrides[key] !== undefined) item[key] = overrides[key]
  }
  applyAuthorOverrides(item, overrides)
  return item
}

export function createStore({ statePath, clock = () => new Date(), random = Math.random } = {}) {
  /** @type {{ feeds: Record<string, any>, sites?: Record<string, any> }} */
  let state = { feeds: {} }
  if (statePath) {
    try {
      state = JSON.parse(readFileSync(statePath, 'utf8'))
    } catch {
      // First boot, or a state file we can't read: start clean.
    }
  }

  function save() {
    if (!statePath) return
    mkdirSync(dirname(statePath), { recursive: true })
    const tmp = `${statePath}.tmp`
    writeFileSync(tmp, JSON.stringify(state, null, 2))
    renameSync(tmp, statePath)
  }

  function seed(name, authorship = null) {
    const now = clock()
    const feed = { name, nonce: nonce(), nextSeq: 1, items: [], fail: null, authorship }
    for (let i = SEED_ITEM_COUNT; i >= 1; i--) {
      const at = new Date(now.getTime() - i * 60 * 60 * 1000)
      feed.items.unshift(buildItem(feed, 'complete', {}, at, random))
      feed.nextSeq += 1
    }
    return feed
  }

  function assertName(name) {
    if (!FEED_NAME_RE.test(name)) {
      const err = new Error('Feed names are lowercase letters, digits and dashes.')
      err.statusCode = 400
      throw err
    }
  }

  /** Any name is created on first use. */
  function feed(name) {
    assertName(name)
    if (!state.feeds[name]) {
      state.feeds[name] = seed(name)
      save()
    }
    return state.feeds[name]
  }

  function has(name) {
    return FEED_NAME_RE.test(name) && Boolean(state.feeds[name])
  }

  function list() {
    return Object.values(state.feeds)
  }

  function addItem(name, preset = 'complete', overrides = {}) {
    const f = feed(name)
    const item = buildItem(f, preset, overrides, clock(), random)
    f.nextSeq += 1
    f.items.unshift(item)
    save()
    return item
  }

  function getItem(name, id) {
    return feed(name).items.find((item) => item.id === Number(id)) ?? null
  }

  /** Change an item in place. Its guid stays, so it is the same item to a poller. */
  function editItem(name, id, changes = {}) {
    const item = getItem(name, id)
    if (!item) return null
    for (const key of OVERRIDABLE) {
      if (key !== 'guid' && changes[key] !== undefined) item[key] = changes[key]
    }
    if (changes.authors !== undefined || changes.author !== undefined) applyAuthorOverrides(item, changes)
    item.editedAt = clock().toISOString()
    save()
    return item
  }

  /** `{ status }`, `{ timeoutMs }` or `{ body }` until cleared with `{}`. */
  function setFail(name, fail = {}) {
    const f = feed(name)
    const next = {}
    if (Number.isInteger(fail.status)) next.status = fail.status
    if (Number.isInteger(fail.timeoutMs)) next.timeoutMs = fail.timeoutMs
    if (typeof fail.body === 'string') next.body = fail.body
    f.fail = Object.keys(next).length ? next : null
    save()
    return f.fail
  }

  /**
   * Give the feed a pool of `count` mock authors and deal them out again to every item that
   * has a byline (not `link-only`), in place: guids stay, so reset if a pipeline already read
   * the items. `{}` goes back to one Fixture Author per item.
   */
  function setAuthors(name, settings = {}) {
    const f = feed(name)
    f.authorship = buildAuthorship(settings)
    for (const item of f.items) {
      if (item.preset !== 'link-only') item.authors = pickAuthors(f.authorship, random)
      delete item.author
    }
    save()
    return f
  }

  /** Back to three items, with new guids. The feed keeps its authors. */
  function reset(name) {
    assertName(name)
    state.feeds[name] = seed(name, state.feeds[name]?.authorship ?? null)
    save()
    return state.feeds[name]
  }

  /** A site host's config: the default until one is set. */
  function siteConfig(host, profile) {
    return normalizeSiteConfig(profile, state.sites?.[host] ?? {})
  }

  /** Merge a partial config into the host's, defects key by key. Throws 400 on a bad field. */
  function setSite(host, profile, raw = {}) {
    const current = state.sites?.[host] ?? {}
    const merged = { ...current, ...raw, defects: { ...current.defects, ...raw.defects } }
    const { profile: _, ...config } = normalizeSiteConfig(profile, merged)
    state.sites = { ...state.sites, [host]: config }
    save()
    return { profile, ...config }
  }

  function resetSite(host, profile) {
    if (state.sites) delete state.sites[host]
    save()
    return siteConfig(host, profile)
  }

  return { feed, has, list, addItem, getItem, editItem, setFail, setAuthors, reset, siteConfig, setSite, resetSite }
}
