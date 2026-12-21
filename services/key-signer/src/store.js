// The signer's DynamoDB table (SIGNER_TABLE): rate counters, spending budgets and the signature log.
//
//   pk = rate#<keyId>#<YYYY-MM-DDTHH>,      sk = rate   count, expiresAt (two hours after the hour)
//   pk = spend#key#<keyId>#<YYYY-MM-DDTHH>, sk = spend  wei, expiresAt (as rate)
//   pk = spend#env#<YYYY-MM-DDTHH>,         sk = spend  wei, expiresAt (as rate)
//   pk = sig#<YYYY-MM-DDTHH>,               sk = <ISO time>#<keyId>#<random>
//                                       keyId, managedAddress (absent for a key not yet tagged),
//                                       message, length, runRef, callerArn, at, signature
//                                       (absent when refused); for a UserOp also userOp (its
//                                       decoded fields) and wouldRefuse (report mode) or refused
//                                       (enforce mode), each the rule
//
// Signature entries never expire. To read an hour of them:
//   aws dynamodb query --table-name <table> --key-condition-expression 'pk = :p' \
//     --expression-attribute-values '{":p":{"S":"sig#2026-12-18T10"}}'
import { randomUUID } from 'node:crypto'
import { PutItemCommand, TransactWriteItemsCommand, UpdateItemCommand } from '@aws-sdk/client-dynamodb'

function expiresAtOf(hourIso) {
  return Date.parse(`${hourIso}:00:00Z`) / 1000 + 2 * 3600
}

function stringMap(fields) {
  const out = {}
  for (const [k, v] of Object.entries(fields)) {
    if (v !== null && v !== undefined) out[k] = { S: String(v) }
  }
  return out
}

export function dynamoStore({ client, table }) {
  return {
    async countAndIncrement(keyId, hourIso) {
      const expiresAt = expiresAtOf(hourIso)
      const out = await client.send(
        new UpdateItemCommand({
          TableName: table,
          Key: { pk: { S: `rate#${keyId}#${hourIso}` }, sk: { S: 'rate' } },
          UpdateExpression: 'ADD #count :one SET expiresAt = :expiresAt',
          ExpressionAttributeNames: { '#count': 'count' },
          ExpressionAttributeValues: { ':one': { N: '1' }, ':expiresAt': { N: String(expiresAt) } },
          ReturnValues: 'UPDATED_NEW',
        }),
      )
      return Number(out.Attributes.count.N)
    },

    /**
     * Adds `wei` to the key's and the environment's spend for the hour in one transaction, only
     * if neither goes over its cap. `{ ok: true }`, or `{ ok: false, over }` with `over` naming
     * the budget (`key`, `env`) that had no room; then nothing was added.
     */
    async chargeBudgets(keyId, hourIso, wei, keyCap, envCap) {
      const amount = BigInt(wei)
      if (amount > BigInt(keyCap)) return { ok: false, over: 'key' }
      if (amount > BigInt(envCap)) return { ok: false, over: 'env' }
      const expiresAt = String(expiresAtOf(hourIso))
      const charge = (pk, cap) => ({
        Update: {
          TableName: table,
          Key: { pk: { S: pk }, sk: { S: 'spend' } },
          UpdateExpression: 'ADD #wei :wei SET expiresAt = :expiresAt',
          ConditionExpression: 'attribute_not_exists(#wei) OR #wei <= :room',
          ExpressionAttributeNames: { '#wei': 'wei' },
          ExpressionAttributeValues: {
            ':wei': { N: amount.toString() },
            ':room': { N: (BigInt(cap) - amount).toString() },
            ':expiresAt': { N: expiresAt },
          },
        },
      })
      try {
        await client.send(
          new TransactWriteItemsCommand({
            TransactItems: [
              charge(`spend#key#${keyId}#${hourIso}`, keyCap),
              charge(`spend#env#${hourIso}`, envCap),
            ],
          }),
        )
        return { ok: true }
      } catch (err) {
        const reasons = err?.name === 'TransactionCanceledException' ? err.CancellationReasons : null
        if (!reasons?.some((r) => r?.Code === 'ConditionalCheckFailed')) throw err
        return { ok: false, over: reasons[0]?.Code === 'ConditionalCheckFailed' ? 'key' : 'env' }
      }
    },

    async logSignature(entry) {
      await client.send(
        new PutItemCommand({
          TableName: table,
          Item: {
            pk: { S: `sig#${entry.at.slice(0, 13)}` },
            sk: { S: `${entry.at}#${entry.keyId}#${randomUUID()}` },
            keyId: { S: entry.keyId },
            ...(entry.managedAddress ? { managedAddress: { S: entry.managedAddress } } : {}),
            message: { S: entry.message },
            length: { N: String(entry.length) },
            runRef: { S: entry.runRef },
            callerArn: { S: entry.callerArn },
            at: { S: entry.at },
            ...(entry.signature ? { signature: { S: entry.signature } } : {}),
            ...(entry.userOp ? { userOp: { M: stringMap(entry.userOp) } } : {}),
            ...(entry.wouldRefuse ? { wouldRefuse: { S: entry.wouldRefuse } } : {}),
            ...(entry.refused ? { refused: { S: entry.refused } } : {}),
          },
          ConditionExpression: 'attribute_not_exists(pk)',
        }),
      )
    },
  }
}
