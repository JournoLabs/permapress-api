import { test } from 'node:test'
import assert from 'node:assert/strict'
import { optimismSepolia } from 'thirdweb/chains'
import {
  CHAIN_PRESETS,
  resolveChainProfile,
  serverRpcUrl,
  accountFactoryAddress,
  toThirdwebChain,
  publishChainConfig,
  seedEasConfig,
} from '../src/chain.js'

test('unset is OP Sepolia, unchanged', () => {
  const p = resolveChainProfile({})
  assert.deepEqual(p, CHAIN_PRESETS['op-sepolia'])
  assert.equal(serverRpcUrl(p), 'https://sepolia.optimism.io')
  assert.equal(accountFactoryAddress(p, {}), '0x76f47d88bfaf670f5208911181fcdc0e160cb16d')
  assert.equal(toThirdwebChain(p), optimismSepolia)
})

test('FEED_PUBLISH_RPC_URL is still the RPC override; CHAIN_RPC_URL wins', () => {
  assert.equal(
    serverRpcUrl(resolveChainProfile({ FEED_PUBLISH_RPC_URL: 'https://rpc.example/' })),
    'https://rpc.example',
  )
  assert.equal(
    serverRpcUrl(
      resolveChainProfile({
        FEED_PUBLISH_RPC_URL: 'https://old.example',
        CHAIN_RPC_URL: 'https://new.example',
      }),
    ),
    'https://new.example',
  )
})

test('a local fork needs its own factory and carries its RPC', () => {
  const env = {
    CHAIN_ID: '31337',
    CHAIN_RPC_URL: 'http://anvil:8545',
    CHAIN_BUNDLER_URL: 'http://bundler:4337',
  }
  const p = resolveChainProfile(env)
  assert.equal(p.id, 31337)
  assert.equal(p.bundlerUrl, 'http://bundler:4337')
  assert.throws(() => accountFactoryAddress(p, env), /THIRDWEB_ACCOUNT_FACTORY_ADDRESS/)
  assert.equal(accountFactoryAddress(p, { THIRDWEB_ACCOUNT_FACTORY_ADDRESS: '0xabc' }), '0xabc')
  const chain = toThirdwebChain(p)
  assert.equal(chain.id, 31337)
  assert.equal(chain.rpc, 'http://anvil:8545')
})

test('bad input fails loudly', () => {
  assert.throws(() => resolveChainProfile({ CHAIN: 'nope' }), /Unknown chain preset/)
  assert.throws(() => resolveChainProfile({ CHAIN_ID: '1.5' }), /CHAIN_ID/)
  assert.throws(
    () => serverRpcUrl(resolveChainProfile({ CHAIN_PUBLIC_RPC_URL: 'none' })),
    /CHAIN_RPC_URL/,
  )
})

test('Seed config: OP Sepolia keeps Seed\'s own chain; another chain is viem-shaped on our RPC', () => {
  const op = resolveChainProfile({})
  assert.deepEqual(publishChainConfig(op, {}), {
    easContractAddress: '0x4200000000000000000000000000000000000021',
    schemaRegistryAddress: '0x4200000000000000000000000000000000000020',
    managedAccountFactoryAddress: '0x76f47d88bfaf670f5208911181fcdc0e160cb16d',
  })
  assert.deepEqual(seedEasConfig(op), {
    chainId: 11155420,
    indexerUrl: 'https://optimism-sepolia.easscan.org/graphql',
  })

  const local = resolveChainProfile({
    CHAIN_ID: '31337',
    CHAIN_NAME: 'Local',
    CHAIN_RPC_URL: 'http://anvil:8545',
    CHAIN_EAS_GRAPHQL_URL: 'none',
    CHAIN_BUNDLER_URL: 'http://bundler:4337',
  })
  assert.throws(() => publishChainConfig(local, {}), /THIRDWEB_ACCOUNT_FACTORY_ADDRESS/)
  const cfg = publishChainConfig(local, { THIRDWEB_ACCOUNT_FACTORY_ADDRESS: '0xfac' })
  assert.equal(cfg.chain.id, 31337)
  assert.deepEqual(cfg.chain.rpcUrls.default.http, ['http://anvil:8545'])
  assert.equal(cfg.managedAccountFactoryAddress, '0xfac')
  assert.deepEqual(seedEasConfig(local), { chainId: 31337 })
})

test('a local chain has no thirdweb services: its bundler, no sponsorship, EOA admin sends', () => {
  const env = { CHAIN_ID: '31337', CHAIN_RPC_URL: 'http://anvil:8545', THIRDWEB_ACCOUNT_FACTORY_ADDRESS: '0xfac' }
  assert.equal(resolveChainProfile(env).thirdwebHosted, false)
  assert.throws(() => publishChainConfig(resolveChainProfile(env), env), /CHAIN_BUNDLER_URL/)
  const withBundler = { ...env, CHAIN_BUNDLER_URL: 'http://bundler:4337/' }
  assert.deepEqual(publishChainConfig(resolveChainProfile(withBundler), withBundler).thirdweb, {
    bundlerUrl: 'http://bundler:4337',
    sponsorGas: false,
    modularWalletMode: 'EOA',
  })
  // A fork reached by a public hostname but keeping OP Sepolia's id is still thirdweb-hosted
  // unless it says otherwise.
  assert.equal(resolveChainProfile({ CHAIN_RPC_URL: 'https://fork.example' }).thirdwebHosted, true)
  assert.equal(
    resolveChainProfile({ CHAIN_RPC_URL: 'https://fork.example', CHAIN_THIRDWEB_HOSTED: '0' }).thirdwebHosted,
    false,
  )
  assert.equal(publishChainConfig(resolveChainProfile({}), {}).thirdweb, undefined)
})

test('the twin preset, reached from a container, matches Seed\'s seedTwinConfig shape', () => {
  const env = {
    CHAIN: 'twin',
    CHAIN_RPC_URL: 'http://host.docker.internal:8545',
    CHAIN_BUNDLER_URL: 'http://host.docker.internal:4337',
    CHAIN_EAS_GRAPHQL_URL: 'http://host.docker.internal:4000/graphql',
    THIRDWEB_ACCOUNT_FACTORY_ADDRESS: '0x76F47D88bfaf670F5208911181fCDC0E160cb16d',
  }
  const p = resolveChainProfile(env)
  assert.equal(p.id, 31337)
  assert.equal(p.thirdwebHosted, false)
  assert.equal(p.explorer.attestation, null)
  const cfg = publishChainConfig(p, env)
  assert.equal(cfg.chain.id, 31337)
  assert.deepEqual(cfg.chain.rpcUrls.default.http, ['http://host.docker.internal:8545'])
  assert.equal(cfg.easContractAddress, '0x4200000000000000000000000000000000000021')
  assert.deepEqual(cfg.thirdweb, {
    bundlerUrl: 'http://host.docker.internal:4337',
    sponsorGas: false,
    modularWalletMode: 'EOA',
  })
  assert.deepEqual(seedEasConfig(p), {
    chainId: 31337,
    indexerUrl: 'http://host.docker.internal:4000/graphql',
  })
  // The twin's factory is OP Sepolia's address, but on another chain it must be named.
  assert.throws(() => accountFactoryAddress(p, {}), /THIRDWEB_ACCOUNT_FACTORY_ADDRESS/)
})
