#!/usr/bin/env node
/**
 * Write .envs/.local/.twin from seed-protocol's .twin/twin.json, for `just up --twin`.
 * Reads only: seed-protocol runs the twin (`bun run twin:up`); this repo just points at it.
 *
 *   node scripts/twin-env.mjs   # SEED_TWIN_JSON overrides the default ../seed-protocol/.twin/twin.json
 *
 * The twin runs on the host. Its URLs say localhost / 127.0.0.1, which inside a container is the
 * container, so they become host.docker.internal. Only chain settings are written: the test
 * accounts' keys in twin.json stay there.
 *
 * Every `twin:up` can move the contracts and resets the chain, so run this (via `just up --twin`)
 * after each one. The app side is permapress `bun run dev:web:twin:api`.
 */

import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const file = process.env.SEED_TWIN_JSON?.trim() || join(root, '../seed-protocol/.twin/twin.json')
const out = join(root, '.envs/.local/.twin')

if (!existsSync(file)) {
  console.error(`No ${file}. Run \`bun run twin:up\` in seed-protocol, or set SEED_TWIN_JSON.`)
  process.exit(1)
}
const twin = JSON.parse(readFileSync(file, 'utf8'))
const c = twin.contracts ?? {}
const missing = [
  ['chainId', twin.chainId],
  ['rpcUrl', twin.rpcUrl],
  ['bundlerUrl', twin.bundlerUrl],
  ['easGraphqlUrl', twin.easGraphqlUrl],
  ['contracts.eas', c.eas],
  ['contracts.schemaRegistry', c.schemaRegistry],
  ['contracts.managedAccountFactory', c.managedAccountFactory],
  ['contracts.seedProtocolExecutor', c.seedProtocolExecutor],
]
  .filter(([, v]) => !v)
  .map(([k]) => k)
if (missing.length > 0) {
  console.error(`${file} is missing ${missing.join(', ')}. Re-run \`bun run twin:up\` in seed-protocol.`)
  process.exit(1)
}

function fromContainer(url) {
  const u = new URL(url)
  if (['localhost', '127.0.0.1', '[::1]'].includes(u.hostname)) u.hostname = 'host.docker.internal'
  return u.toString().replace(/\/$/, '')
}

const env = {
  CHAIN: 'twin',
  CHAIN_ID: twin.chainId,
  CHAIN_RPC_URL: fromContainer(twin.rpcUrl),
  CHAIN_BUNDLER_URL: fromContainer(twin.bundlerUrl),
  CHAIN_EAS_GRAPHQL_URL: fromContainer(twin.easGraphqlUrl),
  CHAIN_EAS_ADDRESS: c.eas,
  CHAIN_SCHEMA_REGISTRY_ADDRESS: c.schemaRegistry,
  THIRDWEB_ACCOUNT_FACTORY_ADDRESS: c.managedAccountFactory,
  // Must equal the app's VITE_MODULAR_ACCOUNT_MODULE_CONTRACT, which the twin plugin also takes
  // from twin.json; otherwise /publish answers 409.
  MODULAR_ACCOUNT_MODULE_CONTRACT: c.seedProtocolExecutor,
}

writeFileSync(
  out,
  [
    `# Written by scripts/twin-env.mjs from ${file}. Don't edit; re-run \`just up --twin\`.`,
    ...Object.entries(env).map(([k, v]) => `${k}=${v}`),
    '',
  ].join('\n'),
)
console.log(`twin: chain ${twin.chainId} · rpc ${env.CHAIN_RPC_URL} · bundler ${env.CHAIN_BUNDLER_URL}`)
console.log(`twin: wrote ${out}`)
