/**
 * The chain feed-publish seals on. The only file here that names a chain.
 *
 * Mirrors permapress `packages/imprint/src/chain.ts` (the app and site resolve the same
 * profile from VITE_CHAIN* / PUBLIC_CHAIN*). Keep the presets and env names in step with it;
 * see permapress's chain-agnostic notes.
 *
 * Env (all optional; unset is OP Sepolia):
 *   CHAIN — preset, default `op-sepolia`
 *   CHAIN_ID, CHAIN_NAME, CHAIN_TESTNET, CHAIN_CURRENCY_NAME, CHAIN_CURRENCY_SYMBOL
 *   CHAIN_RPC_URL — JSON-RPC override (older name: FEED_PUBLISH_RPC_URL)
 *   CHAIN_PUBLIC_RPC_URL, CHAIN_EAS_GRAPHQL_URL, CHAIN_EAS_ADDRESS,
 *   CHAIN_SCHEMA_REGISTRY_ADDRESS, CHAIN_BUNDLER_URL, CHAIN_PAYMASTER_URL,
 *   CHAIN_ADDRESS_EXPLORER, CHAIN_ATTESTATION_EXPLORER — a URL set to `none` is off
 *   CHAIN_THIRDWEB_HOSTED — `0`/`1`; default the preset's, and off for a local chain
 */
import { defineChain } from 'thirdweb'
import { optimismSepolia } from 'thirdweb/chains'
import { ENTRYPOINT_ADDRESS_v0_6 } from 'thirdweb/wallets/smart'

/** The EntryPoint the managed account factory's accounts use (permapress 0319), on every chain. */
export const MANAGED_ACCOUNT_ENTRY_POINT = ENTRYPOINT_ADDRESS_v0_6

export const DEFAULT_CHAIN_PRESET = 'op-sepolia'

export const CHAIN_PRESETS = {
  'op-sepolia': {
    preset: 'op-sepolia',
    id: 11155420,
    name: 'OP Sepolia',
    nativeCurrency: { name: 'Sepolia Ether', symbol: 'ETH', decimals: 18 },
    testnet: true,
    publicRpcUrl: 'https://sepolia.optimism.io',
    rpcUrl: null,
    easGraphqlUrl: 'https://optimism-sepolia.easscan.org/graphql',
    easAddress: '0x4200000000000000000000000000000000000021',
    schemaRegistryAddress: '0x4200000000000000000000000000000000000020',
    bundlerUrl: null,
    paymasterUrl: null,
    thirdwebHosted: true,
    explorer: {
      address: 'https://sepolia-optimism.etherscan.io/address',
      attestation: 'https://optimism-sepolia.easscan.org/attestation/view',
    },
  },
  /**
   * seed-protocol's local twin: OP Sepolia forked under its own chain id. Endpoints change per
   * checkout, so they come from `.twin/twin.json` (`just up --twin` writes the overrides); this
   * preset only carries what is fixed.
   */
  twin: {
    preset: 'twin',
    id: 31337,
    name: 'Seed twin',
    nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
    testnet: true,
    publicRpcUrl: null,
    rpcUrl: null,
    easGraphqlUrl: null,
    easAddress: '0x4200000000000000000000000000000000000021',
    schemaRegistryAddress: '0x4200000000000000000000000000000000000020',
    bundlerUrl: null,
    paymasterUrl: null,
    thirdwebHosted: false,
    explorer: { address: null, attestation: null },
  },
}

const LOCAL_CHAIN_IDS = new Set([31337, 1337])

/**
 * A dev chain (Anvil / Hardhat ids) or one reached through a loopback RPC. Same test as the app's
 * and Seed's `isLocalThirdwebChain`: thirdweb's hosted bundler and paymaster can't reach these.
 * From a container the twin is `host.docker.internal`, which only the chain id catches.
 */
export function isLocalChain(id, rpcUrl) {
  if (LOCAL_CHAIN_IDS.has(id)) return true
  if (!rpcUrl) return false
  try {
    const host = new URL(rpcUrl).hostname.replace(/^\[|\]$/g, '')
    return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host.endsWith('.localhost')
  } catch {
    return false
  }
}

/**
 * thirdweb's managed-account factory on each preset's own chain. Only used when the profile is
 * that preset's chain unchanged; anywhere else THIRDWEB_ACCOUNT_FACTORY_ADDRESS is required.
 */
const PRESET_ACCOUNT_FACTORY = {
  'op-sepolia': '0x76f47d88bfaf670f5208911181fcdc0e160cb16d',
}

function read(env, key) {
  const v = env[key]?.trim()
  return v ? v : undefined
}

function readFlag(env, key) {
  const v = read(env, key)?.toLowerCase()
  return v === undefined ? undefined : v === '1' || v === 'true'
}

function readUrl(env, key, fallback) {
  const v = read(env, key)
  if (v === undefined) return fallback
  if (v.toLowerCase() === 'none') return null
  return v.replace(/\/$/, '')
}

export function resolveChainProfile(env = process.env) {
  const presetKey = read(env, 'CHAIN') ?? DEFAULT_CHAIN_PRESET
  const base = CHAIN_PRESETS[presetKey]
  if (!base) {
    throw new Error(
      `Unknown chain preset "${presetKey}". Known: ${Object.keys(CHAIN_PRESETS).join(', ')}.`,
    )
  }

  const idRaw = read(env, 'CHAIN_ID')
  const id = idRaw === undefined ? base.id : Number(idRaw)
  if (!Number.isInteger(id) || id <= 0) {
    throw new Error(`CHAIN_ID must be a positive integer, got "${idRaw}".`)
  }

  const testnetRaw = read(env, 'CHAIN_TESTNET')?.toLowerCase()
  const publicRpcUrl = readUrl(env, 'CHAIN_PUBLIC_RPC_URL', base.publicRpcUrl)
  const rpcUrl = readUrl(env, 'CHAIN_RPC_URL', readUrl(env, 'FEED_PUBLISH_RPC_URL', base.rpcUrl))
  const local = isLocalChain(id, rpcUrl ?? publicRpcUrl)

  return {
    preset: presetKey,
    id,
    name: read(env, 'CHAIN_NAME') ?? base.name,
    nativeCurrency: {
      name: read(env, 'CHAIN_CURRENCY_NAME') ?? base.nativeCurrency.name,
      symbol: read(env, 'CHAIN_CURRENCY_SYMBOL') ?? base.nativeCurrency.symbol,
      decimals: base.nativeCurrency.decimals,
    },
    testnet: testnetRaw === undefined ? base.testnet : testnetRaw === '1' || testnetRaw === 'true',
    publicRpcUrl,
    rpcUrl,
    easGraphqlUrl: readUrl(env, 'CHAIN_EAS_GRAPHQL_URL', base.easGraphqlUrl),
    easAddress: read(env, 'CHAIN_EAS_ADDRESS') ?? base.easAddress,
    schemaRegistryAddress: read(env, 'CHAIN_SCHEMA_REGISTRY_ADDRESS') ?? base.schemaRegistryAddress,
    bundlerUrl: readUrl(env, 'CHAIN_BUNDLER_URL', base.bundlerUrl),
    paymasterUrl: readUrl(env, 'CHAIN_PAYMASTER_URL', base.paymasterUrl),
    thirdwebHosted: readFlag(env, 'CHAIN_THIRDWEB_HOSTED') ?? (base.thirdwebHosted && !local),
    explorer: {
      address: readUrl(env, 'CHAIN_ADDRESS_EXPLORER', base.explorer.address),
      attestation: readUrl(env, 'CHAIN_ATTESTATION_EXPLORER', base.explorer.attestation),
    },
  }
}

/** RPC for this server: the override, else the public one. */
export function serverRpcUrl(profile) {
  const url = profile.rpcUrl ?? profile.publicRpcUrl
  if (!url) throw new Error(`No RPC for chain ${profile.id}: set CHAIN_RPC_URL.`)
  return url
}

function isUnchangedPreset(profile) {
  return profile.id === CHAIN_PRESETS[profile.preset].id
}

/**
 * Account factory: THIRDWEB_ACCOUNT_FACTORY_ADDRESS, else the preset's when the chain is the
 * preset's own. A factory address from another chain would point at nothing (or something else).
 */
export function accountFactoryAddress(profile, env = process.env) {
  const configured = read(env, 'THIRDWEB_ACCOUNT_FACTORY_ADDRESS')
  if (configured) return configured
  const preset = PRESET_ACCOUNT_FACTORY[profile.preset]
  if (preset && isUnchangedPreset(profile)) return preset
  throw new Error(
    `Missing required env THIRDWEB_ACCOUNT_FACTORY_ADDRESS: no default factory for chain ${profile.id}`,
  )
}

/**
 * thirdweb chain. Unchanged OP Sepolia stays thirdweb's own definition; anything else carries
 * this server's RPC so thirdweb doesn't route it to its edge for that id.
 */
export function toThirdwebChain(profile) {
  if (profile.id === optimismSepolia.id && !profile.rpcUrl) return optimismSepolia
  return defineChain({
    id: profile.id,
    name: profile.name,
    nativeCurrency: profile.nativeCurrency,
    testnet: profile.testnet || undefined,
    rpc: serverRpcUrl(profile),
  })
}

/**
 * Smart-wallet options for a chain without thirdweb's services: its own bundler, no sponsorship
 * (the ManagedAccount pays its gas) and plain-EOA admin sends. Same as the app's
 * `thirdwebWalletOptions` and Seed's `seedTwinConfig`. Undefined on a thirdweb-hosted chain.
 */
export function thirdwebWalletOptions(profile) {
  if (profile.thirdwebHosted) {
    return profile.bundlerUrl ? { bundlerUrl: profile.bundlerUrl } : undefined
  }
  if (!profile.bundlerUrl) {
    throw new Error(
      `${profile.name} (chain ${profile.id}) has no thirdweb-hosted bundler. Set CHAIN_BUNDLER_URL.`,
    )
  }
  return { bundlerUrl: profile.bundlerUrl, sponsorGas: false, modularWalletMode: 'EOA' }
}

/**
 * Chain fields for Seed's `initPublish` (rpcUrl is passed separately). Unchanged OP Sepolia
 * leaves `chain` unset so Seed keeps viem's own definition; anything else is a viem-shaped chain
 * on this server's RPC. Seed throws on managed / modular flows without a factory, so resolve it
 * here, where a missing env names our variable.
 */
export function publishChainConfig(profile, env = process.env) {
  const chain =
    profile.id === optimismSepolia.id
      ? {}
      : {
          chain: {
            id: profile.id,
            name: profile.name,
            nativeCurrency: profile.nativeCurrency,
            rpcUrls: { default: { http: [serverRpcUrl(profile)] } },
            testnet: profile.testnet,
          },
        }
  const managedAccountFactoryAddress = accountFactoryAddress(profile, env)
  const thirdweb = thirdwebWalletOptions(profile)
  return {
    ...chain,
    easContractAddress: profile.easAddress,
    schemaRegistryAddress: profile.schemaRegistryAddress,
    managedAccountFactoryAddress,
    ...(thirdweb ? { thirdweb } : {}),
  }
}

/** `SeedConfig.eas`: the chain Seed reads and records in its local DB. */
export function seedEasConfig(profile) {
  return {
    chainId: profile.id,
    ...(profile.easGraphqlUrl ? { indexerUrl: profile.easGraphqlUrl } : {}),
  }
}
