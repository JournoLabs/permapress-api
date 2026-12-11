#!/usr/bin/env node
/**
 * Run Node sidecars against the sibling ../seed-protocol-sdk instead of npm.
 *
 *   node scripts/seed-sdk-local.mjs link [--skip-build]  # build SDK, pack, point deps at tarballs
 *   node scripts/seed-sdk-local.mjs unlink [version]     # pin every @seedprotocol dep to one npm version
 *   node scripts/seed-sdk-local.mjs check                # exit 1 while any sidecar is linked
 *
 * The app repo uses Bun `link:` (scripts/seed-sdk-local.mjs there). That can't work here:
 * sidecars install inside Docker, where a symlink to ../seed-protocol-sdk points nowhere.
 * So each local package is packed into services/<sidecar>/vendor/*.tgz (git-ignored),
 * which the Dockerfile copies in before installing.
 *
 * Sidecars are discovered, not listed: every services/* package.json with a @seedprotocol
 * dep. `unlink` without a version asks whether to restore the previously pinned version or
 * move to the latest one published on npm.
 *
 * Every local @seedprotocol package a sidecar reaches is packed, not just its direct
 * deps, and pinned with npm overrides: `bun pm pack` writes workspace deps at whatever
 * version the SDK's lockfile last saw, which can be older than the code being packed.
 *
 * Rebuild the images afterwards (`just seed-sdk-link` does it).
 */

import { execSync } from 'node:child_process'
import {
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from 'node:fs'
import { dirname, join } from 'node:path'
import { createInterface } from 'node:readline/promises'
import { fileURLToPath } from 'node:url'

const rootDir = join(dirname(fileURLToPath(import.meta.url)), '..')
const sdkRoot = join(rootDir, '../seed-protocol-sdk')
const SCOPE = '@seedprotocol/'
const VENDOR_SPEC = 'file:vendor/'
const SNAPSHOT = '.npm-versions.json'
const REGISTRY = 'https://registry.npmjs.org'

function run(command, cwd) {
  execSync(command, { stdio: 'inherit', cwd, env: process.env })
}

function readJson(path) {
  return JSON.parse(readFileSync(path, 'utf8'))
}

function writeJson(path, data) {
  writeFileSync(path, `${JSON.stringify(data, null, 2)}\n`)
}

function sortKeys(obj) {
  return Object.fromEntries(Object.entries(obj).sort(([a], [b]) => a.localeCompare(b)))
}

function serviceDir(name) {
  return join(rootDir, 'services', name)
}

function seedDeps(pkg) {
  return Object.fromEntries(
    Object.entries(pkg.dependencies ?? {}).filter(([n]) => n.startsWith(SCOPE)),
  )
}

/** Every sidecar whose package.json depends on a @seedprotocol package. */
function sidecars() {
  return readdirSync(join(rootDir, 'services'))
    .filter((name) => {
      const pkgPath = join(serviceDir(name), 'package.json')
      return existsSync(pkgPath) && Object.keys(seedDeps(readJson(pkgPath))).length > 0
    })
    .sort()
}

function isLinked(pkg) {
  return Object.values(pkg.dependencies ?? {}).some(
    (v) => typeof v === 'string' && v.startsWith(VENDOR_SPEC),
  )
}

/** The @seedprotocol deps a sidecar had before linking, from its snapshot when linked. */
function unlinkedSeedDeps(name) {
  const pkg = readJson(join(serviceDir(name), 'package.json'))
  const snapshotPath = join(serviceDir(name), 'vendor', SNAPSHOT)
  if (isLinked(pkg) && existsSync(snapshotPath)) return readJson(snapshotPath).dependencies
  return seedDeps(pkg)
}

/** name → package dir, for every package in the sibling SDK. */
function localPackages() {
  const map = new Map()
  for (const dir of readdirSync(join(sdkRoot, 'packages'))) {
    const pkgPath = join(sdkRoot, 'packages', dir, 'package.json')
    if (existsSync(pkgPath)) map.set(readJson(pkgPath).name, join(sdkRoot, 'packages', dir))
  }
  return map
}

/** The sidecar's @seedprotocol deps plus every local @seedprotocol package they reach. */
function closure(direct, locals) {
  const seen = new Set()
  const queue = [...direct]
  while (queue.length) {
    const name = queue.shift()
    if (seen.has(name) || !locals.has(name)) continue
    seen.add(name)
    const pkg = readJson(join(locals.get(name), 'package.json'))
    for (const dep of Object.keys(pkg.dependencies ?? {})) {
      if (dep.startsWith(SCOPE)) queue.push(dep)
    }
  }
  return [...seen].sort()
}

/**
 * Drop lockfile entries for vendor tarballs and the copies installed from them. A
 * repacked tarball keeps its name and version, so npm would keep the old checksum and
 * `npm ci` in Docker would fail with EINTEGRITY.
 */
function forgetVendorInLock(dir) {
  const lockPath = join(dir, 'package-lock.json')
  if (!existsSync(lockPath)) return
  const lock = readJson(lockPath)
  for (const [key, entry] of Object.entries(lock.packages ?? {})) {
    if (key && (key.startsWith('vendor/') || entry?.resolved?.startsWith('vendor/') || entry?.resolved?.startsWith(VENDOR_SPEC))) {
      delete lock.packages[key]
    }
  }
  writeJson(lockPath, lock)
  rmSync(join(dir, 'node_modules', '@seedprotocol'), { recursive: true, force: true })
}

function link(name, locals) {
  const dir = serviceDir(name)
  const pkgPath = join(dir, 'package.json')
  const vendor = join(dir, 'vendor')
  const pkg = readJson(pkgPath)
  mkdirSync(vendor, { recursive: true })

  // Snapshot only from an unlinked package.json; relinking keeps the first one.
  if (!isLinked(pkg)) {
    writeJson(join(vendor, SNAPSHOT), { dependencies: seedDeps(pkg), overrides: pkg.overrides ?? null })
  }

  const snapshot = readJson(join(vendor, SNAPSHOT))
  const missing = Object.keys(snapshot.dependencies).filter((n) => !locals.has(n))
  if (missing.length) {
    console.error(`[seed-sdk] ${name}: not in ../seed-protocol-sdk/packages: ${missing.join(', ')}`)
    process.exit(1)
  }
  const packages = closure(Object.keys(snapshot.dependencies), locals)
  for (const file of readdirSync(vendor)) {
    if (file.endsWith('.tgz')) rmSync(join(vendor, file))
  }

  const overrides = { ...(snapshot.overrides ?? {}) }
  for (const packageName of packages) {
    const pkgDir = locals.get(packageName)
    if (!existsSync(join(pkgDir, 'dist'))) {
      console.error(`[seed-sdk] ${packageName} has no dist/; build the SDK first`)
      process.exit(1)
    }
    run(`bun pm pack --quiet --destination "${vendor}"`, pkgDir)
    const { version } = readJson(join(pkgDir, 'package.json'))
    const tgz = `${packageName.slice(1).replace('/', '-')}-${version}.tgz`
    if (!existsSync(join(vendor, tgz))) {
      console.error(`[seed-sdk] Expected ${tgz} in ${vendor}`)
      process.exit(1)
    }
    // Direct deps so `$name` overrides can point every nested copy at the same tarball.
    pkg.dependencies[packageName] = `${VENDOR_SPEC}${tgz}`
    overrides[packageName] = `$${packageName}`
  }
  pkg.dependencies = sortKeys(pkg.dependencies)
  pkg.overrides = sortKeys(overrides)
  writeJson(pkgPath, pkg)

  console.log(`[seed-sdk] ${name}: ${packages.join(', ')}`)
  forgetVendorInLock(dir)
  run('npm install --no-audit --no-fund', dir)
}

/**
 * Drop every installed @seedprotocol package from the lockfile so npm resolves them again.
 * Without this a transitive copy stays at the old version (the packages pin each other
 * exactly), and npm refuses with ERESOLVE when one becomes a peer of another.
 */
function forgetSeedInLock(dir) {
  const lockPath = join(dir, 'package-lock.json')
  if (!existsSync(lockPath)) return
  const lock = readJson(lockPath)
  for (const key of Object.keys(lock.packages ?? {})) {
    if (/(^|\/)node_modules\/@seedprotocol\//.test(key)) delete lock.packages[key]
  }
  writeJson(lockPath, lock)
  rmSync(join(dir, 'node_modules', '@seedprotocol'), { recursive: true, force: true })
}

/** Put a linked sidecar's deps and overrides back to its snapshot and clear vendor/. */
function restoreSnapshot(name, pkg) {
  const dir = serviceDir(name)
  const snapshotPath = join(dir, 'vendor', SNAPSHOT)
  if (!existsSync(snapshotPath)) {
    console.error(`[seed-sdk] ${name}: no ${SNAPSHOT}; restore package.json from git`)
    process.exit(1)
  }
  const snapshot = readJson(snapshotPath)
  for (const [dep, value] of Object.entries(pkg.dependencies)) {
    if (dep.startsWith(SCOPE) && value.startsWith(VENDOR_SPEC)) delete pkg.dependencies[dep]
  }
  Object.assign(pkg.dependencies, snapshot.dependencies)
  if (snapshot.overrides) pkg.overrides = snapshot.overrides
  else delete pkg.overrides

  for (const file of readdirSync(join(dir, 'vendor'))) {
    if (file.endsWith('.tgz') || file === SNAPSHOT) rmSync(join(dir, 'vendor', file))
  }
  forgetVendorInLock(dir)
}

function unlink(name, version) {
  const dir = serviceDir(name)
  const pkgPath = join(dir, 'package.json')
  const pkg = readJson(pkgPath)
  if (isLinked(pkg)) restoreSnapshot(name, pkg)
  const deps = Object.keys(seedDeps(pkg))
  for (const dep of deps) pkg.dependencies[dep] = version
  pkg.dependencies = sortKeys(pkg.dependencies)
  writeJson(pkgPath, pkg)
  forgetSeedInLock(dir)

  console.log(`[seed-sdk] ${name}: ${deps.map((n) => `${n}@${version}`).join(', ')}`)
  run('npm install --no-audit --no-fund', dir)
}

function versionAtHead(name, dep) {
  try {
    const raw = execSync(`git show HEAD:services/${name}/package.json`, {
      cwd: rootDir,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
    })
    return JSON.parse(raw).dependencies?.[dep]
  } catch {
    return undefined // file may not exist at HEAD
  }
}

/**
 * The version the sidecars were pinned to before linking: the snapshot for a linked
 * sidecar, the current value otherwise, git HEAD as a last resort. If they disagree,
 * the most common one wins.
 */
function previousVersion(names) {
  const counts = new Map()
  for (const name of names) {
    for (const [dep, value] of Object.entries(unlinkedSeedDeps(name))) {
      let version = value
      if (!version || version.startsWith(VENDOR_SPEC)) version = versionAtHead(name, dep)
      if (!version || version.startsWith(VENDOR_SPEC)) continue
      counts.set(version, (counts.get(version) ?? 0) + 1)
    }
  }
  if (counts.size > 1) {
    console.log(`[seed-sdk] Previous versions are mixed: ${[...counts.keys()].join(', ')}`)
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] ?? null
}

async function fetchPackument(name) {
  const res = await fetch(`${REGISTRY}/${name.replace('/', '%2F')}`, {
    headers: { accept: 'application/vnd.npm.install-v1+json' },
  })
  if (!res.ok) throw new Error(`${name}: npm registry returned ${res.status}`)
  return res.json()
}

function compareVersions(a, b) {
  const pa = a.split(/[.-]/).map(Number)
  const pb = b.split(/[.-]/).map(Number)
  for (let i = 0; i < 3; i++) if (pa[i] !== pb[i]) return pa[i] - pb[i]
  return 0
}

/**
 * Latest version every package has published. The packages release in lockstep, so
 * this is normally just `latest` on each.
 */
function latestCommonVersion(packuments) {
  const latest = new Set(packuments.map((p) => p['dist-tags']?.latest))
  if (latest.size === 1) return [...latest][0]
  // Out of step: pick the highest `latest` that every package actually has.
  const candidates = [...latest]
    .filter((v) => v && packuments.every((p) => p.versions?.[v]))
    .sort(compareVersions)
  return candidates.at(-1) ?? null
}

async function chooseVersion(previous, latest) {
  const options = []
  if (previous) options.push({ label: `previous (${previous})`, version: previous })
  if (latest && latest !== previous) {
    options.push({ label: `latest on npm (${latest})`, version: latest })
  }
  if (previous && previous === latest) {
    options[0].label = `previous, also latest on npm (${previous})`
  }
  if (options.length === 0) return null
  if (!process.stdin.isTTY) {
    console.log(`[seed-sdk] Not a TTY; using ${options[0].label}`)
    return options[0].version
  }

  console.log('[seed-sdk] Pin @seedprotocol packages to which version?')
  options.forEach((o, i) => console.log(`  ${i + 1}) ${o.label}`))
  console.log('  …or type a version')
  const rl = createInterface({ input: process.stdin, output: process.stdout })
  try {
    for (;;) {
      const answer = (await rl.question('> [1] ')).trim()
      if (answer === '') return options[0].version
      const index = Number(answer)
      if (Number.isInteger(index) && options[index - 1]) {
        return options[index - 1].version
      }
      if (/^v?\d+\.\d+\.\d+/.test(answer)) return answer.replace(/^v/, '')
      console.log('  Enter a number from the list or a version like 0.7.1')
    }
  } finally {
    rl.close()
  }
}

async function cmdUnlink(requested) {
  const names = sidecars()
  const packages = [...new Set(names.flatMap((n) => Object.keys(unlinkedSeedDeps(n))))].sort()

  let packuments
  try {
    packuments = await Promise.all(packages.map(fetchPackument))
  } catch (error) {
    console.error(`[seed-sdk] Could not reach npm: ${error.message}`)
    if (!requested) process.exit(1)
  }

  let version = requested?.replace(/^v/, '')
  if (!version) {
    version = await chooseVersion(previousVersion(names), latestCommonVersion(packuments))
    if (!version) {
      console.error('[seed-sdk] No previous or latest version found; pass one explicitly')
      process.exit(1)
    }
  }

  if (packuments) {
    const unpublished = packages.filter((_, i) => !packuments[i].versions?.[version])
    if (unpublished.length) {
      console.error(`[seed-sdk] ${version} is not published for: ${unpublished.join(', ')}`)
      process.exit(1)
    }
  }

  for (const name of names) unlink(name, version)
}

function check() {
  const linked = sidecars().filter((name) => isLinked(readJson(join(serviceDir(name), 'package.json'))))
  if (linked.length) {
    console.error(`[seed-sdk] Local Seed SDK linked in: ${linked.join(', ')}`)
    console.error('[seed-sdk] Run `just seed-sdk-unlink` before committing.')
    process.exit(1)
  }
  console.log('[seed-sdk] No sidecar is linked')
}

const [cmd, ...args] = process.argv.slice(2)
if (cmd === 'link') {
  if (!existsSync(sdkRoot)) {
    console.error('[seed-sdk] Expected the SDK at ../seed-protocol-sdk')
    process.exit(1)
  }
  if (!args.includes('--skip-build')) {
    console.log('[seed-sdk] Building sibling SDK (build:all -f)…')
    run('bun run build:all -f', sdkRoot)
  }
  const locals = localPackages()
  for (const name of sidecars()) link(name, locals)
  console.log('\n⚠  local Seed SDK linked. Run `just seed-sdk-unlink` before committing.\n')
} else if (cmd === 'unlink') {
  await cmdUnlink(args[0])
} else if (cmd === 'check') {
  check()
} else {
  console.error('Usage: node scripts/seed-sdk-local.mjs link [--skip-build] | unlink [version] | check')
  process.exit(1)
}
