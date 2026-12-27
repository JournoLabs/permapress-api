# Seed SDK issues found running publish server-side

Found while running `@seedprotocol/publish` in a Node server (PermaPress's `feed-publish`
sidecar). It publishes Posts for a ManagedAccount with a publish-automation session key.

Versions: `@seedprotocol/publish` 0.6.7, `@seedprotocol/sdk` 0.6.7,
`@ethereum-attestation-service/eas-sdk` 2.10.0, `thirdweb` 5.121.6, Node 20 (also seen on 25).
Chunk names below are from the 0.6.7 `dist/`.

Ordered roughly by impact (7 and 8 were found later). Each has the symptom, the cause, our workaround and a suggested fix.

---

## 1. `fromThirdwebAccount` ignores the account's client

**Symptom.** From a server, every on-chain step fails with
`Failed to register EAS schema for property html: RPC request failed with status 401 - Unauthorized`.
It fails even when the account was connected with a thirdweb client made from a **secret key**.

**Cause.** `fromThirdwebAccount` (`config-BA9la8B6.js`, `function X`) builds each transaction
with Seed's global client:

```js
const { getClient: n } = await import("./publishAuthorization-….js")…
prepareTransaction({ client: n(), chain: …, to, data, value, gas })
```

`getClient()` creates a client once from `initPublish({ thirdwebClientId })`. Client IDs are
usually locked to the app's domains, so from a server the RPC and bundler return 401. The
account's own client, which carries the secret key, is never used. `initPublish` also has no
secret-key option.

**Workaround.** We keep the wallet that `fromThirdwebAccount` returns, which is already
branded, and replace `txSender.sendTransaction` with a version that calls `prepareTransaction`
with our secret-key client.

**Suggested fix.** Use the account's client if the adapter can get it. Otherwise accept one:
`fromThirdwebAccount(account, { client })`. Optionally add a `thirdwebSecretKey` option to
`initPublish` for server use.

## 2. The default RPC URL is built from the client ID

**Symptom.** Schema reads such as `getSchema` on `0x42…20` return 401 from
`https://11155420.rpc.thirdweb.com/<clientId>`.

**Cause.** With no `rpcUrl`, `chainConfig` builds the RPC URL from `thirdwebClientId`. The same
domain lock applies, as in #1.

**Workaround.** We pass `rpcUrl: 'https://sepolia.optimism.io'` to `initPublish`.

**Suggested fix.** Document that server use needs `rpcUrl`, or a secret key once #1 adds one.

## 3. A publish that fails in under a second is invisible

**Symptom.** `PublishManager.getPublish(seedLocalId)` returns `undefined` from the moment
`createPublish` is called, so the publish looks like it never started. The real error, here
the 401 from #1, only reaches the console as `[checking] failed …`.

**Cause.** The process does spawn synchronously. But when it ends in `failure`, the manager
removes it from `publishProcesses` almost at once. Code that polls `getPublish` never sees the
failure state or `context.error`.

**Workaround.** We call `getPublish` synchronously right after `createPublish` to grab the
actor, then subscribe to it directly.

**Suggested fix.** Have `createPublish` return the actor, or a promise that settles with
success or the error. A failed process could also stay readable until the caller is done
with it.

## 4. `CREATE_PUBLISH` is dropped while the manager is restoring

**Symptom.** A publish sent right after startup does nothing. There is no error and no
process.

**Cause.** The manager machine starts in `restoreFromDb` and handles `CREATE_PUBLISH` only in
`active`. `getService().getSnapshot().status` is already `'active'` (the actor is running)
while the machine's `value` is still `'restoreFromDb'`. In Node, nothing waits for the restore
(the browser path auto-starts on `document`), so the event is silently dropped.

**Workaround.** We call `start()` and poll until `getSnapshot().value === 'active'`.

**Suggested fix.** Defer or queue `CREATE_PUBLISH` during restore, and/or export a
`PublishManager.ready()` promise. Related: the `restoreFromDb` actor's async IIFE has no
`.catch`, so if it rejects the manager stays in `restoreFromDb` forever.

## 5. eas-sdk's ESM build can't load in Node

**Fixed in 0.8.5.** Seed encodes attestation data itself and no longer depends on eas-sdk, so Node
needs no loader hook. The hook is gone from the image and the tests.

**Symptom.** The process crashes on import. Node's ESM loader rejects a named import from
CommonJS `lodash`.

**Cause.** `@ethereum-attestation-service/eas-sdk` 2.10's ESM build does
`import { isEqual } from 'lodash'`. Bundlers allow this; Node does not. Both
`@seedprotocol/sdk` and `@seedprotocol/publish` depend on it. npm `overrides` can't fix it,
because the import specifier is `lodash` itself.

**Workaround.** We use a Node resolve hook (`node --import ./src/register.js`). It sends
`lodash` to `lodash-es`, but only when the import comes from eas-sdk. See
`src/lodashEsmHook.js`.

**Suggested fix.** Report it to eas-sdk (use `lodash-es`, or a default import plus
destructuring), or pin or patch it in Seed until that ships. Add a Node import smoke test to
Seed's CI.

## 6. Node `client.init` requires `endpoints`, and the docs don't say so

**Symptom.** `Config must include endpoints with filePaths and files`.

**Cause.** 0.6.7 requires `config.endpoints` in Node, but the examples pass only `filesDir`.

**Workaround.** We pass `endpoints: { filePaths: filesDir, files: filesDir }`.

**Suggested fix.** Default `endpoints` from `filesDir` in Node, or update the Node example.

## 7. The EAS schema check doesn't normalize lowercase data types

**Symptom.** Automation publish fails with
`Failed to register EAS schema for property html: eth_sendUserOperation error: {"message":"Invalid UserOperation signature or paymaster signature","code":-32507}`.
The `html` schema already exists on-chain (`bytes32 html`).

**Cause.** `ensureEasSchemas.ts` looks up `INTERNAL_DATA_TYPES[property.propertyDef.dataType]`
(around line 191), and those keys are capitalized (`Html`, `Image`). A schema file written
with lowercase types (`"html"`, `"image"`) misses the lookup. It falls back to `string`,
builds `string html`, finds no such schema and tries to register one. The same file's
`dataType === 'Html'` / `'File'` checks (around line 46) miss for the same reason. Elsewhere,
Seed normalizes with `normalizeDataType`, which isn't exported.

**Workaround.** We map the schema file's types onto `INTERNAL_DATA_TYPES` keys,
case-insensitively, before `client.init`. A dry run of `ensureEasSchemasForItem` on a Post
then needs no transactions.

**Suggested fix.** Call `normalizeDataType` in `ensureEasSchemas.ts`, and export it.

## 8. An automation session key can't register a missing schema

**Fixed in 0.7.13.** A session key that meets a missing schema gets `EasSchemasNotRegisteredError`
(`code: 'EAS_SCHEMAS_NOT_REGISTERED'`, `missing`) before any UserOp, and the owner registers a
model's schemas with `ensureEasSchemasForModels`. feed-publish answers that error with a 409 that
tells the owner to Pause the feed and Turn on again; the app's Turn on registers what a Post can
attest.

**Symptom.** The same misleading `Invalid UserOperation signature` as #7, whenever a schema
is genuinely missing.

**Cause.** Automation session keys may call only the Seed executor module
(`approvedTargetsForAutomationPublish`). But `ensureEasSchemasForItem` registers missing
schemas with direct calls to SchemaRegistry `0x42…20`, then names them with EAS `0x42…21`.
The account rejects the call during validation, and the bundler reports that as a signature
error.

**Suggested fix.** Either register the model's schemas at enrollment, while the owner is
signing, or route registration through the executor. Failing that, check for missing schemas
before sending, and fail with a clear message ("schema `string html` is not registered;
automation keys can't register schemas").

---

Already fixed upstream, for the record: enrolling a Router (non-ModularCore) ManagedAccount
failed with `ManagedAccount is not ModularCore`. Fixed by skipping the module install for
Router accounts.
