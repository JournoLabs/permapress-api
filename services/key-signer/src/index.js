// The Lambda entry point (template.yaml's Handler: src/index.handler), built from real clients.
// Env: SIGNER_TABLE, ENVIRONMENT, CREATE_CALLER_ARNS, SIGN_CALLER_ARNS, SIGN_LIMIT_PER_HOUR, and
// the UserOp policy (src/policy.js): POLICY_MODE, CHAIN_ID, ENTRY_POINT, EXECUTOR,
// EXECUTOR_SELECTORS, PAYMASTERS, MAX_PRE_VERIFICATION_GAS, MAX_FEE_PER_GAS,
// MAX_PRIORITY_FEE_PER_GAS, MAX_USER_OP_COST, KEY_SPEND_PER_HOUR, ENV_SPEND_PER_HOUR, MAX_PARTS.
import { DynamoDBClient } from '@aws-sdk/client-dynamodb'
import { KMSClient } from '@aws-sdk/client-kms'
import { makeHandler } from './handler.js'
import { kmsAdapter } from './kms.js'
import { dynamoStore } from './store.js'

export const handler = makeHandler({
  kms: kmsAdapter({ client: new KMSClient({}), environment: process.env.ENVIRONMENT ?? '' }),
  store: dynamoStore({ client: new DynamoDBClient({}), table: process.env.SIGNER_TABLE }),
})
