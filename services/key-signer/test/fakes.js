// Test-only stand-ins for KMS and the DynamoDB store, shaped like src/aws.js's adapters.
import { randomUUID } from 'node:crypto'
import { generatePrivateKey } from 'viem/accounts'
import { KEY_APP_TAG } from '../src/kms.js'
import { kmsLikeSign, publicPoint, spkiOf } from './helpers.js'

function kmsError(name) {
  const err = new Error(name)
  err.name = name
  return err
}

export function fakeKms({ environment = '' } = {}) {
  const keys = new Map()
  const calls = []
  return {
    keys,
    calls,
    async createKey({ grantRef, managedAddress }) {
      calls.push('createKey')
      const keyId = randomUUID()
      const tags = { app: KEY_APP_TAG, ...(environment ? { environment } : {}), grantRef, managedAddress }
      keys.set(keyId, { privateKey: generatePrivateKey(), state: 'Enabled', tags })
      return { keyId }
    },
    async getTags(keyId) {
      calls.push('getTags')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      return { ...key.tags }
    },
    async tagManagedAddress(keyId, managedAddress) {
      calls.push('tagManagedAddress')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      if (key.state === 'PendingDeletion') throw kmsError('KMSInvalidStateException')
      // The role's IAM statement refuses a retag; this stands in for that.
      if (key.tags.managedAddress) throw kmsError('AccessDeniedException')
      key.tags.managedAddress = managedAddress
    },
    async getPublicKey(keyId) {
      calls.push('getPublicKey')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      return spkiOf(publicPoint(key.privateKey))
    },
    async sign(keyId, digest) {
      calls.push('sign')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      if (key.state === 'Disabled') throw kmsError('DisabledException')
      if (key.state === 'PendingDeletion') throw kmsError('KMSInvalidStateException')
      // KMS returns either half of s; the high one exercises the flip.
      return kmsLikeSign(key.privateKey, digest).high
    },
    async disableKey(keyId) {
      calls.push('disableKey')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      if (key.state === 'PendingDeletion') throw kmsError('KMSInvalidStateException')
      key.state = 'Disabled'
    },
    async scheduleKeyDeletion(keyId) {
      calls.push('scheduleKeyDeletion')
      const key = keys.get(keyId)
      if (!key) throw kmsError('NotFoundException')
      if (key.state === 'PendingDeletion') throw kmsError('KMSInvalidStateException')
      key.state = 'PendingDeletion'
    },
  }
}

export function memoryStore() {
  const counts = new Map()
  const spend = new Map()
  const log = []
  const calls = []
  return {
    counts,
    spend,
    log,
    calls,
    async chargeBudgets(keyId, hourIso, wei, keyCap, envCap) {
      calls.push('chargeBudgets')
      const keyPk = `spend#key#${keyId}#${hourIso}`
      const envPk = `spend#env#${hourIso}`
      const amount = BigInt(wei)
      if ((spend.get(keyPk) ?? 0n) + amount > BigInt(keyCap)) return { ok: false, over: 'key' }
      if ((spend.get(envPk) ?? 0n) + amount > BigInt(envCap)) return { ok: false, over: 'env' }
      spend.set(keyPk, (spend.get(keyPk) ?? 0n) + amount)
      spend.set(envPk, (spend.get(envPk) ?? 0n) + amount)
      return { ok: true }
    },
    async countAndIncrement(keyId, hourIso) {
      calls.push('countAndIncrement')
      const k = `rate#${keyId}#${hourIso}`
      const n = (counts.get(k) ?? 0) + 1
      counts.set(k, n)
      return n
    },
    async logSignature(entry) {
      calls.push('logSignature')
      log.push(entry)
    },
  }
}
