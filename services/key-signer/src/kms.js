// The KMS calls the handler makes, over one KMSClient. The function's role may act only on keys
// tagged app=KEY_APP_TAG (template.yaml), so every key is created with that tag, and with
// managedAddress: the managed account the key's session belongs to (permapress 0319).
import {
  CreateKeyCommand,
  DisableKeyCommand,
  GetPublicKeyCommand,
  ListResourceTagsCommand,
  ScheduleKeyDeletionCommand,
  SignCommand,
  TagResourceCommand,
} from '@aws-sdk/client-kms'
import { hexToBytes } from 'viem'

export const KEY_APP_TAG = 'permapress-key-signer'
export const MANAGED_ADDRESS_TAG = 'managedAddress'
const DELETION_WINDOW_DAYS = 30

export function kmsAdapter({ client, environment = '' }) {
  return {
    async createKey({ grantRef, managedAddress }) {
      const out = await client.send(
        new CreateKeyCommand({
          KeySpec: 'ECC_SECG_P256K1',
          KeyUsage: 'SIGN_VERIFY',
          Description: `PermaPress Auto-publish session key for ${grantRef}`,
          Tags: [
            { TagKey: 'app', TagValue: KEY_APP_TAG },
            ...(environment ? [{ TagKey: 'environment', TagValue: environment }] : []),
            { TagKey: 'grantRef', TagValue: grantRef },
            { TagKey: MANAGED_ADDRESS_TAG, TagValue: managedAddress },
          ],
        }),
      )
      return { keyId: out.KeyMetadata.KeyId }
    },

    async getPublicKey(keyId) {
      const out = await client.send(new GetPublicKeyCommand({ KeyId: keyId }))
      return out.PublicKey
    },

    /** The key's tags as { key: value }. A key has a handful, well under one page. */
    async getTags(keyId) {
      const out = await client.send(new ListResourceTagsCommand({ KeyId: keyId }))
      return Object.fromEntries((out.Tags ?? []).map((t) => [t.TagKey, t.TagValue]))
    },

    async tagManagedAddress(keyId, managedAddress) {
      await client.send(
        new TagResourceCommand({
          KeyId: keyId,
          Tags: [{ TagKey: MANAGED_ADDRESS_TAG, TagValue: managedAddress }],
        }),
      )
    },

    async sign(keyId, digest) {
      const out = await client.send(
        new SignCommand({
          KeyId: keyId,
          Message: hexToBytes(digest),
          MessageType: 'DIGEST',
          SigningAlgorithm: 'ECDSA_SHA_256',
        }),
      )
      return out.Signature
    },

    async disableKey(keyId) {
      await client.send(new DisableKeyCommand({ KeyId: keyId }))
    },

    async scheduleKeyDeletion(keyId) {
      await client.send(
        new ScheduleKeyDeletionCommand({ KeyId: keyId, PendingWindowInDays: DELETION_WINDOW_DAYS }),
      )
    },
  }
}
