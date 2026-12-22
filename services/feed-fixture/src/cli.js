/**
 * Drive the fixture from a terminal (the `just feed-*` recipes run this inside
 * the container).
 *
 *   node src/cli.js item  demo [preset] [key=value …]
 *   node src/cli.js edit  demo 5 title="New title"
 *   node src/cli.js fail  demo 500|timeout|garbage|off
 *   node src/cli.js reset demo
 *   node src/cli.js show  demo
 *   node src/cli.js site  ghost [posts=N] [seed=N] [authors=N] [linkBack=url] [<defect>=value …] [reset]
 */
import { request } from 'node:http'
import { parseSiteHosts } from './index.js'
import { joinNames } from './render.js'
import { SITE_PROFILES } from './sites.js'
import { authorsOf, PRESETS } from './store.js'

const base = `http://127.0.0.1:${process.env.FEED_FIXTURE_PORT || 1988}`

function pairs(args) {
  return Object.fromEntries(
    args.map((arg) => {
      const at = arg.indexOf('=')
      if (at < 1) throw new Error(`Expected key=value, got "${arg}"`)
      return [arg.slice(0, at), arg.slice(at + 1)]
    }),
  )
}

async function call(method, path, body) {
  const res = await fetch(`${base}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  })
  const json = await res.json()
  if (!res.ok) throw new Error(json.error ?? res.statusText)
  return json
}

function line(item) {
  const flags = [item.preset, item.category, item.editedAt ? 'edited' : null].filter(Boolean)
  const by = joinNames(authorsOf(item)) || 'no author'
  return `#${item.id}  ${item.title}  (${flags.join(', ')})  ${by}  ${item.guid ?? 'no guid'}`
}

/** A control call to a site: fetch can't set Host, so it goes through node:http. */
function callSite(host, path, body) {
  const { hostname, port } = new URL(base)
  return new Promise((resolve, reject) => {
    const req = request({ hostname, port, path, method: 'POST', headers: { Host: host, 'Content-Type': 'application/json' } }, (res) => {
      const chunks = []
      res.on('data', (c) => chunks.push(c))
      res.on('end', () => {
        const json = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')
        if (res.statusCode >= 400) reject(new Error(json.error ?? `HTTP ${res.statusCode}`))
        else resolve(json)
      })
    })
    req.on('error', reject)
    req.end(body ? JSON.stringify(body) : undefined)
  })
}

const SITE_FIELDS = ['posts', 'seed', 'authors']

/** `posts=120 paywalled=0.1 linkBack=https://…` → a partial site config. */
function siteConfigFrom(args) {
  const config = { defects: {} }
  for (const [key, value] of Object.entries(pairs(args))) {
    const parsed = value === 'null' ? null : Number.isNaN(Number(value)) ? value : Number(value)
    if (SITE_FIELDS.includes(key)) config[key] = parsed
    else if (key === 'linkBack') config.linkBack = value === 'null' ? null : { url: value, on: 'about' }
    else config.defects[key] = parsed
  }
  return config
}

async function site(profile, args) {
  if (!SITE_PROFILES.includes(profile)) throw new Error(`Profile is one of: ${SITE_PROFILES.join(', ')}`)
  const host = Object.entries(parseSiteHosts(process.env.FEED_FIXTURE_SITES)).find(([, p]) => p === profile)?.[0]
  if (!host) throw new Error(`FEED_FIXTURE_SITES names no host for ${profile}.`)
  const config =
    args[0] === 'reset' ? await callSite(host, '/_control/reset') : await callSite(host, '/_control/site', siteConfigFrom(args))
  const defects = Object.entries(config.defects).map(([k, v]) => `${k}=${v}`).join(' ') || 'no defects'
  console.log(`${host}: ${config.posts} posts, seed ${config.seed}, ${defects}${config.linkBack ? `, link back on ${config.linkBack.on}` : ''}`)
}

const FAILS = {
  500: { status: 500 },
  timeout: { timeoutMs: 40000 },
  garbage: { body: 'not a feed' },
  off: {},
}

async function main([command, name = 'demo', ...rest]) {
  switch (command) {
    case 'item': {
      const [first, ...more] = rest
      const preset = first && !first.includes('=') ? first : 'complete'
      const overrides = pairs(first && first.includes('=') ? rest : more)
      if (!PRESETS.includes(preset)) throw new Error(`Preset is one of: ${PRESETS.join(', ')}`)
      console.log(`Added ${line(await call('POST', `/feeds/${name}/items`, { preset, ...overrides }))}`)
      return
    }
    case 'edit': {
      const [id, ...changes] = rest
      console.log(`Edited ${line(await call('PATCH', `/feeds/${name}/items/${id}`, pairs(changes)))}`)
      return
    }
    case 'fail': {
      const mode = rest[0] ?? 'off'
      if (!(mode in FAILS)) throw new Error(`Fail mode is one of: ${Object.keys(FAILS).join(', ')}`)
      const { fail } = await call('POST', `/feeds/${name}/fail`, FAILS[mode])
      console.log(fail ? `${name} now fails: ${JSON.stringify(fail)}` : `${name} serves normally.`)
      return
    }
    case 'reset': {
      const feed = await call('POST', `/feeds/${name}/reset`)
      console.log(`${name} reset to ${feed.items.length} new items.`)
      return
    }
    case 'show': {
      const feed = await call('GET', `/feeds/${name}`)
      console.log(`${name}${feed.fail ? `  failing: ${JSON.stringify(feed.fail)}` : ''}`)
      for (const item of feed.items) console.log(`  ${line(item)}`)
      return
    }
    case 'site':
      await site(name, rest)
      return
    default:
      throw new Error('Usage: cli.js item|edit|fail|reset|show <feed> … | site <profile> …')
  }
}

main(process.argv.slice(2)).catch((err) => {
  console.error(err.message)
  process.exit(1)
})
