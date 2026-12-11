#!/usr/bin/env node
/**
 * Keep each Node sidecar's package-lock.json in step with its package.json.
 *
 *   node scripts/sidecar-locks.mjs sync [--all]  # regenerate stale lockfiles (--all: every one)
 *   node scripts/sidecar-locks.mjs check         # exit 1 while any lockfile is stale
 *
 * The Dockerfiles run `npm ci`, which refuses a lockfile that doesn't satisfy package.json.
 * Bumping a dependency without regenerating the lockfile only shows up at deploy, so
 * `just up` and `just build` run `sync` first.
 *
 * Staleness is `npm ci --dry-run`: the same check the image build makes, without
 * touching node_modules. Regenerating is `npm install --package-lock-only`, which also
 * leaves node_modules alone. Only sidecars that already have a lockfile are managed.
 */

import { execSync } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const rootDir = join(dirname(fileURLToPath(import.meta.url)), '..')
const servicesDir = join(rootDir, 'services')
const NPM_FLAGS = '--ignore-scripts --no-audit --no-fund --loglevel=error'

function sidecars() {
  return readdirSync(servicesDir)
    .filter((name) => existsSync(join(servicesDir, name, 'package-lock.json')))
    .sort()
}

function isStale(name) {
  try {
    execSync(`npm ci --dry-run ${NPM_FLAGS}`, { cwd: join(servicesDir, name), stdio: 'ignore' })
    return false
  } catch {
    return true
  }
}

function regenerate(name) {
  execSync(`npm install --package-lock-only ${NPM_FLAGS}`, {
    cwd: join(servicesDir, name),
    stdio: 'inherit',
  })
}

const [cmd, ...flags] = process.argv.slice(2)
if (cmd === 'sync') {
  const all = flags.includes('--all')
  const targets = sidecars().filter((name) => all || isStale(name))
  for (const name of targets) {
    console.log(`[locks] ${name}: regenerating package-lock.json`)
    regenerate(name)
  }
  if (targets.length && !all) console.log('[locks] Lockfiles changed; commit them with the package.json bump.')
} else if (cmd === 'check') {
  const stale = sidecars().filter(isStale)
  if (stale.length) {
    console.error(`[locks] Out of sync with package.json: ${stale.join(', ')}`)
    console.error('[locks] Run `just lock` and commit the lockfiles.')
    process.exit(1)
  }
  console.log('[locks] Every sidecar lockfile matches its package.json')
} else {
  console.error('Usage: node scripts/sidecar-locks.mjs sync [--all] | check')
  process.exit(1)
}
