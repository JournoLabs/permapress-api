# key-signer

Holds Auto-publish session keys in AWS KMS and signs with them. One Lambda behind a function URL
with IAM auth, deployed in an AWS account of its own, apart from the API's hosting. The API holds
no KMS credentials, only an access key that may call the function URL, so a breach of the API's
hosting exposes no session key.

Each grant gets one KMS key (`ECC_SECG_P256K1`, `SIGN_VERIFY`), which never leaves KMS.

| route | caller | does |
| --- | --- | --- |
| `POST /keys { grantRef, managedAddress }` | create user (Django) | creates a key tagged with the grant and its managed account: `201 { keyId, address }` |
| `POST /keys/tag { keyId, managedAddress }` | create user (Django) | tags a key made before `/keys` took `managedAddress`: `204`, also for the same value again; `409 already_tagged` for another value |
| `POST /sign { keyId, userOp, runRef }` | sign user (feed-publish) | checks the UserOp against the policy, then personal_signs its hash: `200 { signature }`, or in enforce `422 { error: "policy_<rule>" }` |
| `POST /sign { keyId, message, runRef }` | sign user (feed-publish) | personal_signs `message`: `200 { signature }` |
| `POST /keys/disable { keyId }` | create user (Django) | disables the key and schedules its deletion in 30 days: `204`, also on repeat |

`/sign` takes a `userOp` or a `message`, not both (400 `message_or_user_op`). A `userOp` is an
EntryPoint v0.6 UserOp with `sender`, `nonce`, `initCode`, `callData`, `callGasLimit`,
`verificationGasLimit`, `preVerificationGas`, `maxFeePerGas`, `maxPriorityFeePerGas` and
`paymasterAndData`, integers as decimal strings; a field that doesn't parse is 400
`invalid_user_op_<field>`. The signer computes the hash for the stack's EntryPoint and chain id
itself (`src/userOp.js`). A `message` is a raw message of 32 bytes (a UserOp hash, signed blind
until a later phase of the policy's rollout refuses it), 48 bytes (an
ANS-104 data item's deep hash), or the 13 bytes `seed-recovery`, which Seed signs before a data
item to recover the signer's public key (feed-publish signs it once per key); anything else is
400.

Each key may sign `SignLimitPerHour` times per clock hour (default 600), refusals included, then
gets 429 until the next hour. Every signature and every refusal is written to the DynamoDB table
before the answer: key, the key's managed account, the hash or message, length, the caller's
`runRef`, caller ARN, time, the signature (none for a refusal), and for a UserOp its decoded
fields (`sender`, `target`, `selector`, `nonceKey`, `nonceKeyPart`, `paymaster`, each gas and fee
field, `mostCost`) with `wouldRefuse` or `refused` naming the rule. A disabled, deleted or unknown
key answers 404. A caller not allowed on a route answers 403.

## The policy

permapress decision 0319. Every value comes from the stack's parameters, none from the request.
A UserOp is refused for the first rule it breaks:

| rule | holds when |
| --- | --- |
| `policy_sender` | `sender` is the key's `managedAddress` tag; a key with no tag fails it |
| `policy_init_code` | `initCode` is empty |
| `policy_call` | `callData` is `execute(Executor, 0, data)` and `data` calls one of `ExecutorSelectors`; `executeBatch` and anything else fail |
| `policy_nonce_key` | the nonce key is Seed's `publishNonceKey(runRef, part)` for a part from 1 to `MaxParts` |
| `policy_paymaster` | the first 20 bytes of `paymasterAndData` are one of `Paymasters`, or it is empty where `Paymasters` is |
| `policy_gas` | `preVerificationGas`, `maxFeePerGas` and `maxPriorityFeePerGas` are at or under their caps, and the most it can cost is at or under `MaxUserOpCost` |
| `policy_budget` | the most it can cost fits in the key's `KeySpendPerHour` and the environment's `EnvSpendPerHour` for this clock hour |

The most a UserOp can cost is EntryPoint v0.6's prefund: `(callGasLimit + verificationGasLimit ×
3 + preVerificationGas) × maxFeePerGas` with a paymaster, `× 1` instead of `× 3` without. The
budgets are charged at that amount in one DynamoDB transaction with a condition on each total, so
either both go up or neither does. A signed UserOp stays charged whether or not it lands.

A `runRef` starting `anchor:` skips the nonce key rule, and its log entry's `nonceKeyPart` reads
`unchecked`: Seed's `anchorArchive` takes no nonce key yet, so an anchor goes out under a random
one. feed-publish signs anchors as `anchor:<run id>:<anchor try>`. The exemption goes when Seed
ships the option (phase 3 of the plan). `src/nonceKey.js` is Seed's derivation, vendored;
`test/nonceKey.test.js` pins it to `@seedprotocol/publish` at feed-publish's version, so bump the
dev dependency with feed-publish's.

### Report and enforce

`PolicyMode=report` runs every rule and charges the budgets, then signs whatever the result. A
UserOp that breaks a rule is logged with `wouldRefuse`. `PolicyMode=enforce` answers 422 with the
first rule broken and signs nothing; a UserOp refused for another rule isn't charged to the
budgets. In both modes each refusal or would-be refusal writes a log line starting
`KEY_SIGNER_POLICY_REFUSAL`, followed by JSON with the rule, every rule broken, the key, `runRef`
and the decoded fields. The stack's metric filter counts those lines, and the alarm
`key-signer-policy-refusal-<env>` fires on any, emailing `AlarmEmail` through the SNS topic
`key-signer-policy-<env>` (confirm the subscription email AWS sends). A correct feed-publish never
causes one, so each is a bug or someone using the sign user's access key.

feed-publish turns a 422 into `KEY_SIGNER_REFUSED`: a publish over budget answers 503 (Try again
after the hour), any other rule 422; an anchor over budget retries after the next clock hour, any
other rule stops it as `signer_refused` until admin's *Try the preserved copy again*.

### Parameters

| parameter | default | |
| --- | --- | --- |
| `PolicyMode` | `report` | `report` or `enforce` |
| `ChainId` | `11155420` | OP Sepolia |
| `EntryPoint` | `0x5FF137D4b0FDCD49DcA30c7CF57E578a026d2789` | v0.6 |
| `Executor` | `0xa4799d6D6AF110D5d69437488aBC31A5ef8ACA5f` | the Seed executor |
| `ExecutorSelectors` | `0xa1263421` | `multiPublish`, comma-separated |
| `Paymasters` | `0x6442f4729ee8c890d310ef92845d43184a12ee6a` | thirdweb's OP Sepolia paymaster since November 2026, comma-separated; empty means none accepted |
| `MaxPreVerificationGas` | `1289420` | |
| `MaxFeePerGas` | `10003000` | wei |
| `MaxPriorityFeePerGas` | `10000000` | wei |
| `MaxUserOpCost` | `47700000000000` | wei |
| `KeySpendPerHour` | `30000000000000000` | wei; 600 UserOps at `MaxUserOpCost` |
| `EnvSpendPerHour` | `1000000000000000000` | wei |
| `MaxParts` | `8` | |
| `AlarmEmail` | empty | no email when empty |
| `ReservedConcurrency` | `0` | concurrent runs reserved for the function; 0 reserves none |

The per-UserOp defaults are ten times the largest of the nine UserOps session keys signed on OP
Sepolia up to November 2026, and the budgets are set where no publish reaches them. They are the
report week's starting values; the plan says how the week's log sets the numbers for enforce.

Each key carries a `managedAddress` tag, lowercased: the managed account whose session key it is,
which `policy_sender` holds a UserOp's sender to. `/keys` sets it when the key is made and the
role can't create a key without it. Keys made before that get it from `/keys/tag`, which Django's
`tag_signer_keys` calls on every deploy for each grant that isn't revoked. The role may add that
tag only to a key of its environment that has none, so it can't move a key to another account.
`/keys/tag` and its IAM statement go once both stacks refuse bare hashes (phase 4). The handler
reads a key's tags with its public key and keeps both for the life of the container; a key with
no `managedAddress` is read again on its next use.

The signature is `r‖s‖v` with low `s` and `v` of 27 or 28, found by recovering both candidates
against the key's address (`src/ethSignature.js`).

## Tests

```bash
cd services/key-signer; and npm ci
node --test test/*.test.js
```

`npm test` runs the same files. To run one file, name it: `node --test test/handler.test.js`.

`test/localServer.js` serves the handler over plain HTTP with a fake KMS and in-memory store, for
trying feed-publish and Django against it locally. It skips the caller check; never deploy it.

```bash
env PORT=1990 node services/key-signer/test/localServer.js
```

It reads no credentials, but feed-publish won't start with `KEY_SIGNER_URL` set and the rest
missing, so give it any values: `KEY_SIGNER_REGION=us-east-1`, `KEY_SIGNER_SIGN_ACCESS_KEY_ID=local`
and `KEY_SIGNER_SIGN_SECRET_ACCESS_KEY=local`.

## Deploy

A person deploys it, once per environment, from this folder, with credentials for the signer's AWS
account (not the API's). It needs the AWS CLI and the SAM CLI:

```bash
sam build; and sam deploy --stack-name key-signer-staging --region <region> --resolve-s3 --capabilities CAPABILITY_NAMED_IAM --confirm-changeset --parameter-overrides Environment=staging AlarmEmail=<address>
```

`CAPABILITY_NAMED_IAM` is there because the stack names its IAM users; `sam deploy --guided` offers
only `CAPABILITY_IAM` by default, which fails. `--guided` can also write the parameters, the alarm
address included, to `samconfig.toml`, which is gitignored.

`ReservedConcurrency` is 0 (none reserved) because a new AWS account's concurrency quota is too low
to reserve any. The account's quota limits the function until then. Set it to 20 once the account's
quota is at least 120.

The stack makes the function and its URL, the DynamoDB table (kept if the stack is deleted), and two
IAM users with no access keys: `key-signer-create-<env>` for Django and `key-signer-sign-<env>` for
feed-publish, each allowed only to call this function through its URL. The function's role
may use only KMS keys tagged `app=permapress-key-signer` for its environment. Then make one access
key per user:

```bash
aws iam create-access-key --user-name key-signer-create-staging
aws iam create-access-key --user-name key-signer-sign-staging
```

Django and feed-publish read the same environment file. Django uses the create user's key and
feed-publish the sign user's:

```
KEY_SIGNER_URL=<FunctionUrl output>
KEY_SIGNER_REGION=<the stack's region>
KEY_SIGNER_CREATE_ACCESS_KEY_ID=...
KEY_SIGNER_CREATE_SECRET_ACCESS_KEY=...
KEY_SIGNER_SIGN_ACCESS_KEY_ID=...
KEY_SIGNER_SIGN_SECRET_ACCESS_KEY=...
```

With `KEY_SIGNER_URL` unset, Django keeps making local session keys, encrypted with
`AUTOMATION_KEY_SECRET`, as before.

### Updating a stack

An update runs from this folder with the stack's own name, region and environment:

```bash
sam build; and sam deploy --stack-name key-signer-staging --region <region> --resolve-s3 --capabilities CAPABILITY_NAMED_IAM --confirm-changeset --parameter-overrides Environment=staging
```

A parameter left out of `--parameter-overrides` keeps the stack's current value, not the template's
default, so a default changed in the template reaches an existing stack only when it is named. To move staging to enforce with the report week's numbers:

```bash
sam build; and sam deploy --stack-name key-signer-staging --region <region> --resolve-s3 --capabilities CAPABILITY_NAMED_IAM --confirm-changeset --parameter-overrides Environment=staging PolicyMode=enforce MaxUserOpCost=<wei> KeySpendPerHour=<wei> EnvSpendPerHour=<wei>
```

A paymaster move shows up as `policy_paymaster` (would-be) refusals; add the new address to
`Paymasters` and keep the old one until no UserOp names it.

For the policy change (phase 2), deploy the signer in `report` first, then feed-publish and Django
together through the staging deploy. The new signer still signs a bare hash, so the old
feed-publish keeps working in between; an old signer answers a UserOp with 400, which the new
feed-publish reports as the signer unavailable.

For the `managedAddress` change, deploy the signer first, then Django through the staging deploy
straight after. In between, an owner's Turn on fails (the new signer answers `/keys` without
`managedAddress` with 400) and works again once Django is deployed; keys already made keep signing.
Django's `tag_signer_keys` tags the older keys on that deploy. Deployed the other way round, the old
signer ignores the new field and answers 404 for `/keys/tag`, which `tag_signer_keys` logs and
skips, so keys stay untagged until the first Django deploy after the signer's.

## After a breach of the API's hosting

No session key was exposed, so no owner has to act. An attacker with the hosting's access keys could
have asked the signer for signatures until the keys were replaced. Under `enforce`, a UserOp signed
in that time was a publish or anchor through the Seed executor from the key's own managed account,
under the nonce key of the run its `runRef` names (anchors excepted until Seed's option ships),
within the gas caps, and all of them together within `EnvSpendPerHour` for each hour. A 48-byte
data item signature publishes nothing without such a UserOp.

1. Deactivate both users' access keys at once:
   `aws iam update-access-key --user-name key-signer-sign-production --access-key-id <id> --status Inactive`,
   and the same for `key-signer-create-production`.
2. Make new access keys, put them in the API's environment files and deploy the API.
3. Read the signature log for the window, an hour at a time:

   ```bash
   aws dynamodb query --table-name key-signer-production --key-condition-expression 'pk = :p' --expression-attribute-values '{":p":{"S":"sig#2026-12-18T10"}}'
   ```

   Entries with `refused` signed nothing; the alarm emails will have named them already. For each
   signed entry with `userOp`, its `runRef` names the run the UserOp would spend, since the signer
   checked it against the nonce key. Entries whose run Django published at that time are the
   service's own. Check only the rest against the chain: look up their `message` (the UserOp hash)
   in the EntryPoint's `UserOperationEvent` logs, and unpublish what any that landed published. An
   `anchor:` entry names a run the caller chose, as every entry did before 0319, so check each
   anchor that landed against the run Django anchored.
4. Entries without `userOp` with a 32-byte `message` were signed blind (a stack before phase 4 still
   signs them): check every UserOp that landed from a managed account in the window against
   Django's runs as above, by its on-chain nonce key, since their `runRef` proves nothing.

Only a breach of the signer's own AWS account gets past the policy, and needs the keys replaced:
disable every key, and each owner renews their grant.
