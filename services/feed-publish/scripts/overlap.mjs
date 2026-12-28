#!/usr/bin/env node
/**
 * Publishes from several ManagedAccounts at the same time through one feed-publish process, against
 * seed-protocol's twin, and checks that every Post landed once, from the right account, with its
 * own content. Run by hand; `npm test` doesn't pick it up.
 *
 *   node scripts/overlap.mjs           three accounts, ten posts each, one at a time within an
 *                                      account, then a round of three with a 25 MB image in one
 *   node scripts/overlap.mjs --memory  peak memory for bags of 0 to 25 MiB, one publish at
 *                                      a time and three at once
 *
 * Needs `bun run twin:up` in seed-protocol, Docker, the image `just build feed-publish` makes and
 * `npm ci` here. It leaves the local stack alone: each check starts its own feed-publish container
 * from this checkout's src/, held to 1 CPU and 2 GB, with an empty database,
 * and removes it at the end. Uploads go to a stand-in for the gateway inside this script, so
 * nothing reaches Arweave and no secret is needed.
 *
 * Env: SEED_TWIN_JSON (default ../seed-protocol/.twin/twin.json beside this repository),
 *   FEED_PUBLISH_IMAGE (default permapress_api_local_feed_publish).
 */
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { randomBytes, randomUUID } from 'node:crypto'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { crc32, deflateSync } from 'node:zlib'
import { ethers } from 'ethers'
import { privateKeyToAccount, smartWallet } from 'thirdweb/wallets'
import '@seedprotocol/sdk/node'
import { client as seedClient } from '@seedprotocol/sdk/node'
import { ensureEasSchemasForModels, initPublish, seedTwinConfig } from '@seedprotocol/publish'
import {
  deployManagedAccountViaFactory,
  enrollPublishAutomation,
  fromThirdwebAccount,
  getClient,
  getManagedAccountWallet,
} from '@seedprotocol/publish/thirdweb'
import { seedGatewayConfig } from '../src/gateway.js'

const run = promisify(execFile)
const service = join(dirname(fileURLToPath(import.meta.url)), '..')
const twinFile =
  process.env.SEED_TWIN_JSON?.trim() || join(service, '../../../seed-protocol/.twin/twin.json')
const image = process.env.FEED_PUBLISH_IMAGE?.trim() || 'permapress_api_local_feed_publish'

const ACCOUNTS = 3
const POSTS_PER_ACCOUNT = 10
const LARGE_IMAGE_BYTES = 25 * 1000 * 1000
const MiB = 1024 * 1024
/**
 * Seed reads logs up to a head block it caches for a few seconds, so `/lookup` answers `needs_check`
 * for a post that has only now sealed. Django asks minutes later; the checks here wait it out.
 */
const HEAD_CACHE_MS = 5000
// What the real gateway takes to answer a small upload, so publishes overlap as they would there.
const UPLOAD_MS = 1000

if (!existsSync(twinFile)) {
  console.error(`No ${twinFile}. Run \`bun run twin:up\` in seed-protocol, or set SEED_TWIN_JSON.`)
  process.exit(1)
}
const twin = JSON.parse(readFileSync(twinFile, 'utf8'))
const provider = new ethers.JsonRpcProvider(twin.rpcUrl, twin.chainId, { staticNetwork: true })
const eas = new ethers.Contract(
  twin.contracts.eas,
  [
    'event Attested(address indexed recipient, address indexed attester, bytes32 uid, bytes32 indexed schemaUID)',
    'function getAttestation(bytes32) view returns (tuple(bytes32 uid, bytes32 schema, uint64 time, uint64 expirationTime, uint64 revocationTime, bytes32 refUID, address recipient, address attester, bool revocable, bytes data))',
  ],
  provider,
)

/** The gateway routes a publish uses: the batch upload, and the read that checks it is there. */
async function startGateway() {
  const server = createServer((req, res) => {
    const chunks = []
    req.on('data', (c) => {
      if (chunks.length === 0) chunks.push(c) // only the item count is read
    })
    req.on('end', () => {
      const answer = (status, body, wait = 0) =>
        setTimeout(() => {
          res.writeHead(status, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify(body))
        }, wait)
      if (req.method === 'POST' && req.url.endsWith('/api/upload/arweave/batch')) {
        const total = chunks[0].readUInt32BE(0)
        answer(200, { total, succeeded: total, failed: 0 }, UPLOAD_MS)
        setTimeout(() => server.emit('uploaded'), UPLOAD_MS)
      } else if (req.url.includes('/api/upload/arweave/data/')) {
        answer(200, {})
      } else if (req.url.includes('/api/upload/arweave/status/')) {
        answer(404, {}) // Seed takes this as "not known yet" and asks again some other time
      } else {
        console.warn(`gateway: no answer for ${req.method} ${req.url}`)
        answer(404, { error: 'Not found' })
      }
    })
  })
  server.keepAliveTimeout = 300_000 // as seed-gateway-proxy sets it
  await new Promise((resolve) => server.listen(0, '0.0.0.0', resolve))
  return server
}

/** Runs `work` and says how long it took. */
async function timed(label, work) {
  const start = performance.now()
  const result = await work
  console.log(`${label}: ${((performance.now() - start) / 1000).toFixed(1)} s`)
  return result
}

const containers = new Set()

async function startFeedPublish(gatewayPort) {
  const name = `feed-publish-overlap-${randomUUID().slice(0, 8)}`
  const inContainer = (url) => url.replace(/localhost|127\.0\.0\.1/, 'host.docker.internal')
  const env = {
    CHAIN: 'twin',
    CHAIN_ID: twin.chainId,
    CHAIN_RPC_URL: inContainer(twin.rpcUrl),
    CHAIN_BUNDLER_URL: inContainer(twin.bundlerUrl),
    CHAIN_EAS_GRAPHQL_URL: inContainer(twin.easGraphqlUrl),
    CHAIN_EAS_ADDRESS: twin.contracts.eas,
    CHAIN_SCHEMA_REGISTRY_ADDRESS: twin.contracts.schemaRegistry,
    THIRDWEB_ACCOUNT_FACTORY_ADDRESS: twin.contracts.managedAccountFactory,
    MODULAR_ACCOUNT_MODULE_CONTRACT: twin.contracts.seedProtocolExecutor,
    // The twin uses its own bundler, so thirdweb's services are never called.
    THIRDWEB_CLIENT_ID: 'overlap',
    THIRDWEB_SECRET_KEY: 'overlap',
    SEED_GATEWAY_PROXY_URL: `http://host.docker.internal:${gatewayPort}/api/seed-gateway`,
    FEED_PUBLISH_FILES_DIR: '/var/lib/feed-publish',
  }
  containers.add(name)
  await run('docker', [
    'run', '-d', '--name', name,
    '--cpus', '1', '--memory', '2g', '--memory-swap', '2g',
    '--add-host', 'host.docker.internal:host-gateway',
    '-p', '127.0.0.1::1987',
    '-v', `${join(service, 'src')}:/app/src:ro`,
    '-v', `${join(service, 'seedSchema.json')}:/app/seedSchema.json:ro`,
    ...Object.entries(env).flatMap(([k, v]) => ['-e', `${k}=${v}`]),
    image,
  ])
  const { stdout } = await run('docker', ['port', name, '1987/tcp'])
  const url = `http://${stdout.trim().split('\n')[0]}`
  for (let i = 0; ; i++) {
    const ok = await fetch(`${url}/health`).then((r) => r.ok, () => false)
    if (ok) return { name, url }
    if (i > 240) throw new Error(`${name} didn't start: ${(await run('docker', ['logs', name])).stderr}`)
    await new Promise((r) => setTimeout(r, 500))
  }
}

async function removeContainers(names = [...containers]) {
  if (names.length) await run('docker', ['rm', '-f', '-v', ...names]).catch(() => {})
  for (const name of names) containers.delete(name)
}

/** The most memory feed-publish's process has held, in MB. */
async function peakMb(server) {
  const { stdout } = await run('docker', ['exec', server.name, 'grep', 'VmHWM', '/proc/1/status'])
  return Math.round((Number(stdout.match(/(\d+) kB/)[1]) * 1024) / 1e6)
}

/** A ManagedAccount with the executor installed and a session key enrolled, as Turn on leaves one. */
async function makeAccount() {
  const client = getClient()
  const admin = privateKeyToAccount({ client, privateKey: ethers.Wallet.createRandom().privateKey })
  const options = getManagedAccountWallet().getConfig().executionMode.smartAccount
  const managed = await smartWallet(options).connect({ client, personalAccount: admin })
  for (const address of [admin.address, managed.address]) {
    await provider.send('hardhat_setBalance', [address, ethers.toQuantity(ethers.parseEther('10'))])
  }
  await deployManagedAccountViaFactory({ adminAddress: admin.address, signingAccount: admin })
  const sessionKey = ethers.Wallet.createRandom()
  await enrollPublishAutomation({
    managedAddress: managed.address,
    sessionKeyAddress: sessionKey.address,
    userWallet: fromThirdwebAccount(managed, { kind: 'smart' }),
    admin: fromThirdwebAccount(admin),
  })
  return { managedAddress: managed.address, sessionKeyPrivateKey: sessionKey.privateKey }
}

/** Registers what a Post attests and the chain lacks, as Turn on does. A second run only reads. */
async function ensureSchemas(gatewayPort) {
  const filesDir = mkdtempSync(join(tmpdir(), 'overlap-'))
  try {
    const schema = JSON.parse(readFileSync(join(service, 'seedSchema.json'), 'utf8'))
    await seedClient.init({
      config: {
        filesDir,
        schema,
        eas: seedTwinConfig(twin).eas,
        gateway: seedGatewayConfig(`http://127.0.0.1:${gatewayPort}/api/seed-gateway`),
      },
      addresses: [],
      syncFromEasOnAddressChange: false,
    })
    const wallet = ethers.Wallet.createRandom()
    await provider.send('hardhat_setBalance', [wallet.address, ethers.toQuantity(ethers.parseEther('10'))])
    const account = privateKeyToAccount({ client: getClient(), privateKey: wallet.privateKey })
    const { registered } = await ensureEasSchemasForModels(['Post'], fromThirdwebAccount(account), {
      schemaName: schema.metadata.name,
    })
    if (registered.length) console.log(`registered ${registered.length} schema(s) on the twin`)
  } finally {
    rmSync(filesDir, { recursive: true, force: true })
  }
}

/** Publications already on the twin's fork, since every Auto-publish post names one. */
async function somePublications(count) {
  const res = await fetch(twin.easGraphqlUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      query: `{ attestations(take: ${count}, where: { schema: { is: { schema: { equals: "bytes32 publication" } } }, revoked: { equals: false } }) { id } }`,
    }),
  })
  const found = (await res.json()).data.attestations.map((a) => a.id)
  assert.equal(found.length, count, 'the twin’s indexer has no Publications; run twin:up without --light-index')
  return found
}

/** A valid PNG of about `bytes`, of noise so nothing can shrink it. */
function noisePng(bytes) {
  const width = 1024
  const height = Math.max(1, Math.round(bytes / (width * 3 + 1)))
  const rows = Buffer.concat(
    Array.from({ length: height }, () => Buffer.concat([Buffer.from([0]), randomBytes(width * 3)])),
  )
  const chunk = (type, data) => {
    const body = Buffer.concat([Buffer.from(type), data])
    const out = Buffer.alloc(body.length + 8)
    out.writeUInt32BE(data.length, 0)
    body.copy(out, 4)
    out.writeUInt32BE(crc32(body), body.length + 4)
    return out
  }
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width, 0)
  header.writeUInt32BE(height, 4)
  header.set([8, 2, 0, 0, 0], 8)
  return Buffer.concat([
    Buffer.from('89504e470d0a1a0a', 'hex'),
    chunk('IHDR', header),
    chunk('IDAT', deflateSync(rows, { level: 0 })),
    chunk('IEND', Buffer.alloc(0)),
  ])
}

function makeBag(publication, imageBytes = 0) {
  const id = randomUUID()
  return {
    title: `Overlap ${id}`,
    slug: `overlap-${id}`,
    summary: `Summary of ${id}`,
    importUrl: `https://example.com/${id}`,
    datePublished: new Date().toISOString(),
    html: `<h1>Overlap ${id}</h1>${`<p>${id} says the same thing again.</p>`.repeat(100)}`,
    publication,
    ...(imageBytes
      ? { featureImage: `data:image/png;base64,${noisePng(imageBytes).toString('base64')}` }
      : {}),
  }
}

async function post(server, path, body) {
  const res = await fetch(`${server.url}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ chainId: twin.chainId, ...body }),
  })
  return { status: res.status, ...(await res.json()) }
}

/** One post, as Django sends it: the block first, then the publish under the run's own key. */
async function publish(server, account, bag) {
  const nonceKey = `run:${randomUUID()}:0`
  const { blockNumber } = await post(server, '/block', {})
  const startedAt = performance.now()
  const answer = await post(server, '/publish', {
    ...account,
    propertyBag: bag,
    nonceKey,
    fromBlock: blockNumber,
  })
  return {
    ...answer,
    managedAddress: account.managedAddress,
    title: bag.title,
    nonceKey,
    fromBlock: blockNumber,
    startedAt,
    endedAt: performance.now(),
  }
}

/** Why the chain disagrees with feed-publish's answer for `r`, or null when it doesn't. */
async function mismatch(server, r) {
  const account = r.managedAddress.toLowerCase()
  const seed = await eas.getAttestation(r.seedUid)
  if (seed.attester.toLowerCase() !== account) return `attested by ${seed.attester}`
  const found = await post(server, '/lookup', r)
  if (found.outcome !== 'sealed') return `/lookup says ${found.outcome}: ${found.error ?? JSON.stringify(found)}`
  if (found.seedUid !== r.seedUid) return `/lookup found ${found.seedUid}`
  // What the account attested in the transaction holds this post's title and no other. A bundler can
  // put several accounts' publishes in one transaction, so other accounts' attestations are theirs.
  const receipt = await provider.getTransactionReceipt(found.transactionHash)
  const uids = receipt.logs
    .filter((l) => l.address.toLowerCase() === twin.contracts.eas.toLowerCase())
    .map((l) => eas.interface.parseLog(l))
    .filter((e) => e?.name === 'Attested')
    .map((e) => e.args.uid)
  const attestations = (await Promise.all(uids.map((uid) => eas.getAttestation(uid)))).filter(
    (a) => a.attester.toLowerCase() === account,
  )
  const text = attestations.map((a) => Buffer.from(a.data.slice(2), 'hex').toString('latin1')).join('\n')
  const titles = [...new Set(text.match(/Overlap [0-9a-f-]{36}/g))]
  if (titles.length !== 1 || titles[0] !== r.title) return `titles ${titles.join(', ') || 'missing'}`
  return null
}

/**
 * One publish that isn't counted. The twin fetches the forked state a publish reads the first time
 * it is read, which can outlast Seed's RPC timeout; nothing is sent then, and the next try finds it.
 */
async function warmUp(server, account, publication) {
  for (let i = 0; i < 4; i++) {
    const r = await publish(server, account, makeBag(publication))
    if (r.outcome === 'sealed') return
    console.log(`warm-up: ${r.error}`)
  }
  throw new Error('No publish sealed on the twin, even alone.')
}

function overlapped(results) {
  return results.filter((r) =>
    results.some(
      (o) =>
        o.managedAddress !== r.managedAddress && o.startedAt < r.endedAt && r.startedAt < o.endedAt,
    ),
  ).length
}

async function check(server, results, { posts, minOverlap }) {
  for (const r of results.filter((r) => r.outcome !== 'sealed')) {
    console.error(`not sealed (${r.status}, ${r.code ?? 'no code'}): ${r.error}`)
  }
  const sealed = results.filter((r) => r.outcome === 'sealed')
  await new Promise((resolve) => setTimeout(resolve, HEAD_CACHE_MS))
  const problems = await Promise.all(sealed.map((r) => mismatch(server, r)))
  problems.forEach((p, i) => p && console.error(`${sealed[i].seedUid}: ${p}`))
  const bad = problems.filter(Boolean).length
  const beside = overlapped(results)
  const seconds = results.map((r) => (r.endedAt - r.startedAt) / 1000).sort((a, b) => a - b)
  console.log(
    `${sealed.length} sealed, ${bad} mismatched, ${beside} beside another account's; ` +
      `median ${seconds[seconds.length >> 1].toFixed(1)} s, longest ${seconds.at(-1).toFixed(1)} s`,
  )
  assert.equal(sealed.length, posts)
  assert.equal(new Set(sealed.map((r) => r.seedUid)).size, posts)
  assert.equal(bad, 0)
  assert.ok(beside >= minOverlap, `only ${beside} publishes overlapped another account's`)
}

async function proveOverlap(gatewayPort, publications) {
  const [server, ...accounts] = await Promise.all([
    timed('feed-publish started', startFeedPublish(gatewayPort)),
    ...publications.map(() => timed('account ready', makeAccount())),
  ])
  await timed('warm-up', warmUp(server, accounts[0], publications[0]))
  const small = await Promise.all(
    accounts.map(async (account, i) => {
      const results = []
      for (let n = 0; n < POSTS_PER_ACCOUNT; n++) {
        results.push(await publish(server, account, makeBag(publications[i])))
      }
      return results
    }),
  )
  await check(server, small.flat(), { posts: ACCOUNTS * POSTS_PER_ACCOUNT, minOverlap: 20 })
  const large = await Promise.all(
    accounts.map((account, i) =>
      publish(server, account, makeBag(publications[i], i === 0 ? LARGE_IMAGE_BYTES : 0)),
    ),
  )
  await check(server, large, { posts: ACCOUNTS, minOverlap: ACCOUNTS })
  console.log(`peak memory ${await peakMb(server)} MB`)
}

/**
 * Peaks from a new process each, so one case's garbage doesn't count against the next. A case ends
 * once its uploads are answered: by then the files have been decoded, signed and sent, and what is
 * left is a small transaction, which the twin takes most of a minute over.
 */
async function measureMemory(_port, publications) {
  const accounts = await Promise.all(publications.map(() => makeAccount()))
  const measure = async ({ mib, atOnce }) => {
    const gateway = await startGateway()
    let uploads = 0
    const uploaded = new Promise((resolve) => {
      gateway.on('uploaded', () => ++uploads === atOnce && resolve())
    })
    const server = await startFeedPublish(gateway.address().port)
    const bags = accounts.slice(0, atOnce).map((_, i) => makeBag(publications[i], (mib * MiB * 3) / 4))
    let done = false
    const refused = bags.map(async (bag, i) => {
      const r = await publish(server, accounts[i], bag).catch((err) => ({ error: err.message }))
      // Removing the container below drops the requests still waiting on the twin.
      if (!done && r.outcome !== 'sealed') throw new Error(`${mib} MiB × ${atOnce}: ${r.error}`)
      return new Promise(() => {})
    })
    await Promise.race([uploaded, ...refused])
    done = true
    const peak = await peakMb(server)
    await removeContainers([server.name])
    gateway.close()
    return { 'bag MiB': mib, 'at once': atOnce, 'peak MB': peak }
  }
  const rows = []
  for (const mib of [0, 1, 4, 5, 6, 8, 25]) {
    rows.push(...(await Promise.all([1, 3].map((atOnce) => measure({ mib, atOnce })))))
  }
  console.table(rows)
}

initPublish({
  ...seedTwinConfig(twin).publish,
  uploadApiBaseUrl: 'http://127.0.0.1:1', // this process uploads nothing
  thirdwebClientId: 'overlap',
  useModularExecutor: true,
  // Enrolling refuses an account that holds ETH; with no paymaster on the twin, ours must.
  maxAutomationExposureWei: ethers.parseEther('100'),
})

// Seed logs every send; only what this script says matters here.
console.info = () => {}
const log = console.log
console.log = (...args) => {
  if (!String(args[0]).startsWith('[seed:')) log(...args)
}
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.once(signal, () => void removeContainers().finally(() => process.exit(1)))
}

let failed = false
const gateway = await startGateway()
try {
  const [publications] = await Promise.all([
    somePublications(ACCOUNTS),
    timed('schemas ready', ensureSchemas(gateway.address().port)),
  ])
  const measure = process.argv.includes('--memory') ? measureMemory : proveOverlap
  await measure(gateway.address().port, publications)
} catch (err) {
  failed = true
  console.error(err)
  for (const name of containers) {
    const { stdout, stderr } = await run('docker', ['logs', '--tail', '40', name])
    console.error(stdout + stderr)
  }
} finally {
  await removeContainers()
  gateway.close()
}
process.exit(failed ? 1 : 0)
