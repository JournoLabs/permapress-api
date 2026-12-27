/**
 * Internal feed-publish sidecar: seal Posts from mapped property bags using a
 * Seed publish-automation session key (ManagedAccount + executor module).
 *
 * Not exposed on public Traefik — Django/Celery reach it on the Docker network.
 *
 *   FEED_PUBLISH_PORT=1987 node src/index.js
 *
 * Every POST names `chainId`, which must be this server's (409 otherwise).
 *
 *   POST /block   → { blockNumber }. Django saves it before a run's first publish under a key.
 *   POST /lookup  { managedAddress, nonceKey, fromBlock, modelName? } → what landed under the key:
 *                 { outcome: none | sealed | partial | reverted | needs_check, seedUid?,
 *                 seedUids?, transactionHash?, transactionHashes? } (src/nonceKey.js). Sends
 *                 nothing. After `partial`, a /publish under the same key sends the rest.
 *   POST /gas     { managedAddress, nonceKey, fromBlock } → { outcome: 'sealed', gasUsed } (a
 *                 decimal string) or { outcome: 'retry' } when the lookup isn't sealed: the gas
 *                 what landed under the key used, for the Re-publish report (src/gas.js).
 *   POST /publish { managedAddress, sessionKeyPrivateKey | sessionKey, propertyBag, nonceKey,
 *                 fromBlock, executorAddress?, modelName? } → 200 { outcome: 'sealed', seedUid }.
 *                 `modelName` is Post (the default) or Identity, a stand-in published before the
 *                 post that names it (permapress 0251); /lookup under its key names it too.
 *                 A try under a key something was sent under continues that Post from the parts recorded
 *                 (src/resume.js). On a key spent with no record here, what landed under it,
 *                 with code NONCE_KEY_SPENT: 200 when it sealed, 409 when it reverted or needs
 *                 a person (parts without the Post included). 502 { outcome: 'unknown' } when
 *                 Seed can't tell whether its send landed, or lost the bundler or RPC after
 *                 sending; 503 when a service didn't respond before anything was sent. 500
 *                 { outcome: 'needs_check', code: NONCE_KEY_UNUSED } when the wallet sent
 *                 without the key.
 *   POST /anchor  { seedUid, managedAddress, sessionKeyPrivateKey | sessionKey, nonceKey,
 *                 fromBlock, executorAddress?, anchorTry?, resumeFrom? } → the preserved copy of the Publish the run
 *                 sealed under its key (permapress 0264, src/anchor.js): 200 { outcome: anchored,
 *                 anchorUid, manifestTx, coveredUntil, alreadyAnchored }, { outcome: retry, code,
 *                 resume? } or { outcome: stopped, reason }. Django treats a 5xx as a retry.
 *
 * The session key is `sessionKeyPrivateKey` (a local key) or `sessionKey: { keyId, address }`, a
 * key the key signer holds in KMS (src/remoteSigner.js); one or the other, else 400. A remote key
 * signs through the signer with the run's nonce key as its runRef, or for an anchor
 * `anchor:<run id>:<anchorTry>`. The signer unreachable, at its hourly limit or over its hourly
 * spending budget is a 503 (nothing was published); a key it no longer has is a 409 (renew the
 * grant); a UserOp its policy refuses for any other rule is a 422 with the rule (permapress 0319).
 *
 * Env:
 *   THIRDWEB_CLIENT_ID
 *   THIRDWEB_SECRET_KEY — a server key from the same thirdweb project. The client ID only
 *     works from the app's allowed domains; from here every thirdweb call is a 401.
 *   CHAIN, CHAIN_ID, CHAIN_RPC_URL, … (optional; the chain profile, default OP Sepolia —
 *     see src/chain.js). FEED_PUBLISH_RPC_URL is still read as the RPC override.
 *     `CHAIN=twin` (via `just up --twin`) seals on seed-protocol's running twin; a chain without
 *     thirdweb's services needs CHAIN_BUNDLER_URL and a funded ManagedAccount.
 *   SEED_GATEWAY_PROXY_URL — our seed-gateway-proxy (e.g. http://seed-gateway-proxy:1985/api/seed-gateway).
 *     Uploads, Arweave reads and GraphQL all go through it; never a seedprotocol.io host.
 *   MODULAR_ACCOUNT_MODULE_CONTRACT
 *   THIRDWEB_ACCOUNT_FACTORY_ADDRESS (optional on OP Sepolia; required on any other chain)
 *   FEED_PUBLISH_FILES_DIR — where the Seed database is kept between processes, in a
 *     subdirectory per chain id (Seed records the chain and refuses another). Deploys mount a
 *     volume here: a try of a split publish resumes from the rows an earlier process recorded
 *     (src/resume.js). Unset is a fresh temp dir per process, which can't resume after a restart.
 *   FEED_PUBLISH_WAIT_MS (optional; default 240000) — how long a publish may go without a new
 *     part recorded before it is stopped. A value that isn't a whole number of ms, here or in
 *     FEED_PUBLISH_MAX_WAIT_MS, stops startup.
 *   KEY_SIGNER_URL, KEY_SIGNER_REGION, KEY_SIGNER_SIGN_ACCESS_KEY_ID, KEY_SIGNER_SIGN_SECRET_ACCESS_KEY —
 *     the key signer's function URL and its sign user's access key. Needed only for grants
 *     whose key is in KMS; with none of them such a publish answers 503. With KEY_SIGNER_URL set
 *     and any other missing, the process doesn't start, for local-key grants too.
 *   FEED_PUBLISH_MAX_WAIT_MS (optional; default 285000) — the most a publish waits however its
 *     parts land. Must stay under Django's FEED_PUBLISH_TIMEOUT_SECONDS (300 s), so a timeout here
 *     is the one that's reported.
 */
import { createServer } from 'node:http'
import { mkdirSync, mkdtempSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { ethers } from 'ethers'
import { createThirdwebClient } from 'thirdweb'
import { privateKeyToAccount, smartWallet } from 'thirdweb/wallets'

// Node platform facades (SQLite via libsql)
import '@seedprotocol/sdk/node'
import { client as seedClient, Item } from '@seedprotocol/sdk/node'
import { findPublishAttemptsByNonceKey, resolveSeedGatewayEndpoints } from '@seedprotocol/sdk'
import {
  initPublish,
  PublishManager,
  fromEthersWallet,
  findPublishByNonceKey,
  publishNonceKey,
  anchorArchive,
  getPublishConfig,
} from '@seedprotocol/publish'
import { VERSION_SCHEMA_UID } from '@seedprotocol/eas'
import {
  fromThirdwebAccount,
  seedAccountNonce,
  seedPaymaster,
} from '@seedprotocol/publish/thirdweb'
import {
  MANAGED_ACCOUNT_ENTRY_POINT,
  resolveChainProfile,
  serverRpcUrl,
  accountFactoryAddress,
  toThirdwebChain,
  publishChainConfig,
  seedEasConfig,
} from './chain.js'
import { anchorRunRef, chainReads, runAnchor } from './anchor.js'
import { publishErrorResponse } from './errors.js'
import { seedGatewayConfig } from './gateway.js'
import { lookupNonceKey, parseModelName, parseNonceKeyRequest, publishUnderKey } from './nonceKey.js'
import { gasUnderKey } from './gas.js'
import { bootstrapOnce } from './bootstrap.js'
import { readJsonBody, trimEnv } from './http-util.js'
import { startPublish, stopRestoredRuns } from './resume.js'
import { waitForPublishDone, waitTimesFromEnv } from './wait.js'
import {
  remoteSessionKey,
  sessionKeyFromBody,
  signerClientFromEnv,
  SignerUnavailable,
} from './remoteSigner.js'

const DEFAULT_PORT = 1987
// A /publish carries the post with its files as base64 data URIs. Seed refuses a publish over
// 100 MiB of files (maxUploadBytes), which is 134 MiB as base64, so anything larger than this
// would fail there anyway.
const MAX_BODY_BYTES = 160 * 1024 * 1024
// Resolved at startup: a bad CHAIN* value fails the container, not the first publish.
const chainProfile = resolveChainProfile()
// Built at startup so a signer that is only half configured stops the process and names what is
// missing, instead of failing each publish as if the signer were down.
const signer = signerClientFromEnv()
// Read at startup for the same reason: a bad wait time would time out every publish at once.
const waitTimes = waitTimesFromEnv()
const chain = toThirdwebChain(chainProfile)
const __dirname = dirname(fileURLToPath(import.meta.url))
const seedSchema = JSON.parse(
  readFileSync(join(__dirname, '../seedSchema.json'), 'utf8'),
)

function requireEnv(name, why = '') {
  const v = trimEnv(process.env[name])
  if (!v) throw new Error(`Missing required env ${name}${why}`)
  return v
}

function thirdwebSecretKey() {
  return requireEnv(
    'THIRDWEB_SECRET_KEY',
    ': a server key from the thirdweb project (the client ID only works from the app)',
  )
}

function sendJson(res, status, body) {
  const payload = JSON.stringify(body)
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(payload),
  })
  res.end(payload)
}

/** For /health only; ensureBootstrapped is what requests wait on. */
let bootstrapped = false

/** The Seed database's directory: kept under FEED_PUBLISH_FILES_DIR, one per chain. */
function seedFilesDir() {
  const base = trimEnv(process.env.FEED_PUBLISH_FILES_DIR)
  if (!base) {
    console.warn(
      'feed-publish: FEED_PUBLISH_FILES_DIR is unset; a split publish cut short by a restart can’t resume.',
    )
    return mkdtempSync(join(tmpdir(), `feed-publish-seed-${chainProfile.id}-`))
  }
  const dir = join(base, String(chainProfile.id))
  mkdirSync(dir, { recursive: true })
  return dir
}

async function bootstrap() {
  const thirdwebClientId = requireEnv('THIRDWEB_CLIENT_ID')
  const secretKey = thirdwebSecretKey()
  const gateway = seedGatewayConfig(
    requireEnv('SEED_GATEWAY_PROXY_URL', ': our seed-gateway-proxy URL'),
  )
  const endpoints = await resolveSeedGatewayEndpoints(gateway)
  const modularAccountModuleContract = requireEnv('MODULAR_ACCOUNT_MODULE_CONTRACT')

  initPublish({
    ...publishChainConfig(chainProfile),
    thirdwebClientId,
    // Seed's own thirdweb client (bundler, contracts) authenticates with this.
    thirdwebSecretKey: secretKey,
    // Seed otherwise builds its RPC URL from the client ID, which is domain-locked.
    rpcUrl: serverRpcUrl(chainProfile),
    uploadApiBaseUrl: endpoints.uploadApiBaseUrl,
    arweaveGraphqlUrl: endpoints.arweaveGraphqlUrl,
    useModularExecutor: true,
    modularAccountModuleContract,
    autoDeployManagedAccount: false,
    autoDeployEip7702ModularAccount: false,
  })

  // The database is kept between processes so a later try of a run continues the parts an
  // earlier one recorded (Seed 0.8.4). No run restored from it signs or sends with a wallet this
  // process registered: see stopRestoredRuns below.
  if (!seedClient.isInitialized()) {
    await seedClient.init({
      config: {
        filesDir: seedFilesDir(),
        gateway,
        schema: seedSchema,
        eas: seedEasConfig(chainProfile),
      },
      addresses: [],
      syncFromEasOnAddressChange: false,
    })
  }

  // Node doesn't start the publish manager on its own; ready() runs restore. With no wallet
  // registered, a restored run would wait for one for ever, and createPublish refuses a seed whose
  // run is waiting. Stopping them records each `interrupted`, and the next try under its key goes
  // on from its recorded parts with that request's session key (src/resume.js).
  await PublishManager.ready()
  const stopped = stopRestoredRuns(PublishManager)
  if (stopped.length) {
    console.log(`feed-publish stopped ${stopped.length} restored publish(es) for their next try: ${stopped.join(', ')}`)
  }
  bootstrapped = true
}

// Shared by concurrent requests: a second bootstrap's stopRestoredRuns could stop a publish the
// first request had already started.
const ensureBootstrapped = bootstrapOnce(bootstrap)

let provider = null

function blockProvider() {
  provider ??= new ethers.JsonRpcProvider(serverRpcUrl(chainProfile), chainProfile.id, {
    staticNetwork: true,
  })
  return provider
}

/**
 * The session key's two faces: thirdweb's personalAccount (signs UserOp hashes) and Seed's signer
 * (signs data items, and is the address Seed checks the automation session for). A local key is a
 * private key here; a remote one signs through the key signer, naming `runRef` in its log.
 */
function sessionKeyAccounts(client, sessionKey, runRef) {
  if (sessionKey.keyId) {
    if (!signer) throw new SignerUnavailable('KEY_SIGNER_URL is unset in feed-publish')
    return remoteSessionKey({
      address: sessionKey.address,
      runRef,
      // A UserOp that doesn't hash to what thirdweb asks for on this EntryPoint is never sent to
      // the signer.
      entryPoint: MANAGED_ACCOUNT_ENTRY_POINT,
      chainId: chainProfile.id,
      sign: (payload, ref) => signer.sign(sessionKey.keyId, payload, ref),
    })
  }
  const pk = sessionKey.privateKey.startsWith('0x')
    ? sessionKey.privateKey
    : `0x${sessionKey.privateKey}`
  return {
    personalAccount: privateKeyToAccount({ client, privateKey: pk }),
    seedSigner: fromEthersWallet(new ethers.Wallet(pk)).signer,
  }
}

async function buildAutomationWallet(managedAddress, sessionKey, runRef) {
  const factoryAddress = accountFactoryAddress(chainProfile)
  // The secret key authorizes the bundler and paymaster calls from a server.
  const client = createThirdwebClient({ secretKey: thirdwebSecretKey() })
  const { personalAccount, seedSigner } = sessionKeyAccounts(client, sessionKey, runRef)
  const sponsorGas = chainProfile.thirdwebHosted
  const sw = smartWallet({
    chain,
    // No paymaster off thirdweb's hosted chains: the ManagedAccount pays (fund it on the twin).
    sponsorGas,
    factoryAddress,
    overrides: {
      accountAddress: managedAddress,
      // Unset: thirdweb's hosted bundler (and paymaster) for the chain id. A local chain
      // needs its own; thirdweb asks the bundler URL for sponsorship too, hence sponsorGas.
      ...(chainProfile.bundlerUrl ? { bundlerUrl: chainProfile.bundlerUrl } : {}),
      // thirdweb's estimate is too low for large publishes; the hook raises callGasLimit 1.2x
      // before the paymaster signs. It calls the paymaster and bundler itself, so it needs the
      // secret-key client. Unsponsored wallets (the twin) still get thirdweb's estimate.
      ...(sponsorGas
        ? { paymaster: seedPaymaster(client, chain, chainProfile.bundlerUrl) }
        : {}),
      // Asks Seed which EntryPoint nonce key the send now going out uses, so a publish under
      // CreatePublishOptions.nonceKey goes out at that key's sequence 0 (Seed 0.8.1).
      getAccountNonce: seedAccountNonce,
    },
  })
  const account = await sw.connect({ client, personalAccount })
  // txSender: UserOps on the ManagedAccount, signed by the session key. An Account
  // doesn't carry its client; pass the secret-key one for its sends.
  // signer: the session key itself. Seed checks isAutomationSessionActive(managed,
  // signer.address); the smart account's own signer reports the managed address, so
  // Seed would fall back to the browser's in-app wallet and fail.
  // pinsNonce: the wallet's getAccountNonce is seedAccountNonce, so Seed may send under a nonce
  // key. Without it a publish with nonceKey fails NONCE_KEY_NOT_PINNED before uploading.
  const wallet = {
    ...fromThirdwebAccount(account, { client, pinsNonce: true }),
    signer: seedSigner,
  }

  return { wallet, dataItemSigner: seedSigner }
}

async function publishPropertyBag({
  modelName,
  managedAddress,
  sessionKey,
  propertyBag,
  nonceKey,
}) {
  await ensureBootstrapped()

  const bag =
    propertyBag && typeof propertyBag === 'object' ? { ...propertyBag } : {}
  const { wallet, dataItemSigner } = await buildAutomationWallet(managedAddress, sessionKey, nonceKey)

  // confirmUpload: nobody is here to agree to a large upload, and the limit Seed asks about is a
  // browser's memory. Over 100 MiB still fails with UploadTooLargeError.
  // nonceKey: every try of a run, the first included, goes out under the run's key, so one of
  // them can land however many processes they span. A first try without it would be unpinned,
  // and a Try again under the key could land beside it.
  // A try under a key something was sent under continues that Post from its recorded parts.
  const { item, proc, resumed, existing } = await startPublish({
    manager: PublishManager,
    Item,
    findAttempts: findPublishAttemptsByNonceKey,
    partKey: publishNonceKey,
    managedAddress,
    modelName,
    propertyBag: bag,
    nonceKey,
    wallet,
    options: { dataItemSigner, confirmUpload: true, nonceKey },
  })
  const { seedLocalId } = item
  if (resumed) {
    console.log(`feed-publish ${seedLocalId} ${existing ? 'already running' : 'resuming'} under ${nonceKey}`)
  }
  if (!proc) {
    // Seed resolves undefined for a missing address, a seed already running, or a seed with an
    // open attestation attempt; startPublish settles that attempt before it gets here.
    const blocker = await PublishManager.publishBlocker(seedLocalId).catch(() => 'unknown')
    throw new Error(`Publish did not start (publish blocker: ${blocker})`)
  }

  try {
    await waitForPublishDone(proc, seedLocalId, waitTimes.waitMs, waitTimes.maxWaitMs)
  } catch (err) {
    // Django marks the run failed, and its Try again continues the Post under the same key from
    // the parts recorded, so this run must not go on in the background.
    try {
      PublishManager.stopPublish(seedLocalId)
    } catch (stopErr) {
      console.error('feed-publish stopPublish failed:', stopErr)
    }
    throw err
  }

  // Prefer live item seedUid after seal
  let seedUid = item.seedUid
  if (!seedUid) {
    try {
      const refreshed = await Item.create({ seedLocalId, modelName })
      seedUid = refreshed?.seedUid
    } catch {
      // fall through
    }
  }
  if (!seedUid || typeof seedUid !== 'string') {
    throw new Error('Publish completed but seedUid is missing')
  }
  return { seedUid }
}

/**
 * The checks /publish and /anchor share: the run's ManagedAccount, its session key, and the
 * executor the key was enrolled for. A { status, error } to send, or null.
 */
function automationRequestProblem(body) {
  // Django sends the executor the grant's session key was enrolled for: its only
  // approved call target. Through any other executor the UserOp would revert, so
  // say how to fix it instead. Older grants don't record one and go through; Seed refuses
  // those before sending, and publishErrorResponse says the same thing.
  const configuredExecutor = trimEnv(process.env.MODULAR_ACCOUNT_MODULE_CONTRACT)
  if (
    typeof body.executorAddress === 'string' &&
    configuredExecutor &&
    body.executorAddress.toLowerCase() !== configuredExecutor.toLowerCase()
  ) {
    return {
      status: 409,
      error:
        'This feed’s publish automation was set up for an older Seed executor. Pause the feed and Turn on again to renew it.',
    }
  }
  if (typeof body.managedAddress !== 'string' || !body.managedAddress.startsWith('0x')) {
    return { status: 400, error: 'Missing managedAddress' }
  }
  const found = sessionKeyFromBody(body)
  if (found.error) return { status: found.status, error: found.error }
  return null
}

async function anchorPublish({ seedUid, managedAddress, sessionKey, key, anchorTry, resumeFrom }) {
  await ensureBootstrapped()
  const easAddress = getPublishConfig().easContractAddress
  const { wallet, dataItemSigner } = await buildAutomationWallet(
    managedAddress,
    sessionKey,
    anchorRunRef(key.nonceKey, anchorTry),
  )
  return runAnchor({
    seedUid,
    sender: managedAddress,
    ...key,
    easAddress,
    versionSchemaUid: VERSION_SCHEMA_UID,
    resumeFrom,
    find: findPublishByNonceKey,
    ...chainReads(blockProvider(), easAddress, chainProfile.easGraphqlUrl),
    // The session key's wallet sends as the ManagedAccount, the Version's attester, by the route
    // a publish takes; anchorArchive refuses any other attester.
    anchor: ({ asOf, expectedAttestations, resumeFrom: resume }) =>
      anchorArchive(
        { seedUid, modelName: 'Post' },
        { asOf, expectedAttestations, wallet, dataItemSigner, resumeFrom: resume },
      ),
  })
}

const host = trimEnv(process.env.FEED_PUBLISH_HOST) ?? '0.0.0.0'
const port = Number(trimEnv(process.env.FEED_PUBLISH_PORT) || DEFAULT_PORT)

const server = createServer(async (req, res) => {
  const url = req.url ?? '/'
  const pathname = url.split('?', 1)[0]

  if (req.method === 'GET' && (pathname === '/health' || pathname === '/')) {
    sendJson(res, 200, { ok: true, bootstrapped, chainId: chainProfile.id })
    return
  }

  if (req.method !== 'POST') {
    sendJson(res, 405, { error: 'Method not allowed' })
    return
  }

  let body
  try {
    body = await readJsonBody(req, MAX_BODY_BYTES)
  } catch (err) {
    const tooLarge = err?.statusCode === 413
    sendJson(res, tooLarge ? 413 : 400, { error: tooLarge ? err.message : 'Invalid JSON' })
    return
  }

  // Django sends the chain it scoped the pipeline and grant to. Sealing on another would
  // attest with a session key that chain never authorized, or on the wrong chain entirely
  // (0156); a block or a lookup from another chain would mean nothing.
  if (body.chainId !== chainProfile.id) {
    sendJson(res, 409, {
      error: `This server publishes on chain ${chainProfile.id}, not ${body.chainId ?? 'an unnamed chain'}.`,
    })
    return
  }

  try {
    if (pathname === '/block') {
      // Django saves this before a run's first publish under a nonce key; findPublishByNonceKey
      // reads EntryPoint's logs from it.
      const blockNumber = await blockProvider().getBlockNumber()
      sendJson(res, 200, { blockNumber })
      return
    }

    if (pathname === '/lookup') {
      // What landed under a run's nonce key, for Try again. Reads the chain; sends nothing.
      const managedAddress = body.managedAddress
      if (typeof managedAddress !== 'string' || !managedAddress.startsWith('0x')) {
        sendJson(res, 400, { error: 'Missing managedAddress' })
        return
      }
      const key = parseNonceKeyRequest(body)
      if (key.error) {
        sendJson(res, 400, { error: key.error })
        return
      }
      const model = parseModelName(body)
      if (model.error) {
        sendJson(res, 400, { error: model.error })
        return
      }
      // findPublishByNonceKey reads through initPublish's RPC and the Seed schema's uids.
      await ensureBootstrapped()
      const landed = await lookupNonceKey({
        find: findPublishByNonceKey,
        readHead: () => blockProvider().getBlockNumber(),
        sender: managedAddress,
        ...key,
        ...model,
      })
      sendJson(res, 200, landed)
      return
    }

    if (pathname === '/gas') {
      // The Re-publish report's gas per post. Reads the chain; sends nothing.
      const managedAddress = body.managedAddress
      if (typeof managedAddress !== 'string' || !managedAddress.startsWith('0x')) {
        sendJson(res, 400, { error: 'Missing managedAddress' })
        return
      }
      const key = parseNonceKeyRequest(body)
      if (key.error) {
        sendJson(res, 400, { error: key.error })
        return
      }
      await ensureBootstrapped()
      const answer = await gasUnderKey({
        lookup: () =>
          lookupNonceKey({
            find: findPublishByNonceKey,
            readHead: () => blockProvider().getBlockNumber(),
            sender: managedAddress,
            ...key,
          }),
        readReceipt: (hash) => blockProvider().getTransactionReceipt(hash),
        entryPoint: MANAGED_ACCOUNT_ENTRY_POINT,
        sender: managedAddress,
      })
      sendJson(res, 200, answer)
      return
    }

    if (pathname === '/anchor') {
      const problem = automationRequestProblem(body)
      if (problem) {
        sendJson(res, problem.status, { error: problem.error })
        return
      }
      if (typeof body.seedUid !== 'string' || !/^0x[0-9a-fA-F]{64}$/.test(body.seedUid)) {
        sendJson(res, 400, { error: 'Missing seedUid' })
        return
      }
      const key = parseNonceKeyRequest(body)
      if (key.error) {
        sendJson(res, 400, { error: key.error })
        return
      }
      const resumeFrom =
        body.resumeFrom && typeof body.resumeFrom === 'object' ? body.resumeFrom : undefined
      const { status, body: answer } = await anchorPublish({
        seedUid: body.seedUid,
        managedAddress: body.managedAddress,
        sessionKey: sessionKeyFromBody(body).sessionKey,
        key,
        anchorTry: body.anchorTry,
        resumeFrom,
      })
      sendJson(res, status, answer)
      return
    }

    if (pathname === '/publish') {
      const managedAddress = body.managedAddress
      const { sessionKey } = sessionKeyFromBody(body)
      const propertyBag = body.propertyBag
      const problem = automationRequestProblem(body)
      if (problem) {
        sendJson(res, problem.status, { error: problem.error })
        return
      }
      if (!propertyBag || typeof propertyBag !== 'object') {
        sendJson(res, 400, { error: 'Missing propertyBag' })
        return
      }
      // Required: a try without the run's key would be unpinned (see publishPropertyBag).
      const key = parseNonceKeyRequest(body)
      if (key.error) {
        sendJson(res, 400, { error: key.error })
        return
      }
      const model = parseModelName(body)
      if (model.error) {
        sendJson(res, 400, { error: model.error })
        return
      }
      const { status, body: answer } = await publishUnderKey({
        publish: () =>
          publishPropertyBag({
            ...model,
            managedAddress,
            sessionKey,
            propertyBag,
            nonceKey: key.nonceKey,
          }),
        find: findPublishByNonceKey,
        readHead: () => blockProvider().getBlockNumber(),
        sender: managedAddress,
        ...key,
        ...model,
        bytesSent: Buffer.byteLength(JSON.stringify(propertyBag)),
      })
      sendJson(res, status, answer)
      return
    }

    sendJson(res, 404, { error: 'Not found' })
  } catch (err) {
    const { status, body } = publishErrorResponse(err)
    console.error('feed-publish error:', err instanceof Error ? err.message : body.error)
    sendJson(res, status, body)
  }
})

server.listen(port, host, () => {
  console.log(`feed-publish listening on http://${host}:${port}`)
  console.log(`feed-publish sealing on ${chainProfile.name} (${chainProfile.id})`)
})
