/**
 * Drive the fixture from a terminal (the `just feed-*` recipes run this inside
 * the container).
 *
 *   node src/cli.js item  demo [preset] [key=value …]
 *   node src/cli.js edit  demo 5 title="New title"
 *   node src/cli.js fail  demo 500|timeout|garbage|off
 *   node src/cli.js reset demo
 *   node src/cli.js show  demo
 */
import { joinNames } from './render.js'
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
    default:
      throw new Error('Usage: cli.js item|edit|fail|reset|show <feed> …')
  }
}

main(process.argv.slice(2)).catch((err) => {
  console.error(err.message)
  process.exit(1)
})
