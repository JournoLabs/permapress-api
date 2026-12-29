# feed-publish
#
# Internal Node sidecar: Seed session-key publish for premium RSS pipelines.
# Django/Celery call http://feed-publish:1987 (Docker network only; no Traefik).
#
# Uses @seedprotocol/publish and @seedprotocol/sdk from npm.
#
# seedSchema.json is a copy of permapress packages/app/seedSchema.json, ids included
# (pre-commit adds the final newline). Copy it again whenever the SPA's changes:
# Item.create rejects a key the model doesn't have, so a field the SPA added fails every
# run that maps it. permapress_api/auto_publish/tests/test_feed_publish_schema.py checks
# the map targets.
#
# Required env (Compose / .envs):
#   THIRDWEB_CLIENT_ID
#   THIRDWEB_SECRET_KEY — server key from the same thirdweb project. The app's client ID is
#     locked to its domains, so every call from this container is a 401 without it.
#   MODULAR_ACCOUNT_MODULE_CONTRACT
#   SEED_GATEWAY_PROXY_URL — our seed-gateway-proxy; uploads and Arweave reads go through it
#   THIRDWEB_ACCOUNT_FACTORY_ADDRESS (optional on OP Sepolia; required on any other chain)
#   FEED_PUBLISH_FILES_DIR — the Seed database, kept in a subdirectory per chain id. The
#     compose files mount a named volume here, so a Try again of a split publish sends the
#     parts left after a restart (src/resume.js). Unset, each process starts a fresh temp dir.
#   KEY_SIGNER_URL, KEY_SIGNER_REGION, KEY_SIGNER_SIGN_ACCESS_KEY_ID,
#     KEY_SIGNER_SIGN_SECRET_ACCESS_KEY — the key signer (services/key-signer) and its sign user's
#     access key, for grants whose session key is in KMS (`sessionKey` in the body). With none
#     set such a publish answers 503, and grants with a local key work. With KEY_SIGNER_URL set and
#     any other missing, feed-publish doesn't start and names what is missing. A UserOp goes to the
#     signer as the UserOp itself, after checking it hashes to what thirdweb asks to sign
#     (src/remoteSigner.js, permapress 0319); a policy refusal is a 422 with its rule, or a 503
#     for the hourly spending budget.
#   FEED_PUBLISH_WAIT_MS / FEED_PUBLISH_MAX_WAIT_MS (optional) — a publish stops after 240 s
#     without a new part recorded, and after 285 s in all (under Django's 300 s). In ms; a value
#     that isn't a whole number stops startup and names the variable.
#
# Chain (optional; unset is OP Sepolia — src/chain.js, mirrors permapress
# packages/imprint/src/chain.ts):
#   CHAIN (preset), CHAIN_ID, CHAIN_NAME, CHAIN_RPC_URL (older name FEED_PUBLISH_RPC_URL;
#   default https://sepolia.optimism.io), CHAIN_BUNDLER_URL, CHAIN_EAS_GRAPHQL_URL, …
#   Set them in .envs/.<env>/.django like the thirdweb keys. Django reads the same
#   CHAIN_ID and sends it with every /publish; a different chain is a 409.
#
# Routes: POST /publish, /block, /lookup, /gas and /anchor (src/index.js's header). Every /publish goes out
# under the run's nonce key from Django (Seed 0.8.1 CreatePublishOptions.nonceKey), through a
# wallet whose getAccountNonce is seedAccountNonce, wrapped with pinsNonce. /lookup reads what
# landed under a key (findPublishByNonceKey, modelName Post); src/nonceKey.js maps it to one
# outcome.
#
# POST /update (permapress 0269) patches a Post Auto-publish already published. Seed 0.8.5 can't
# read one seed by uid into the local database, so each update makes the ManagedAccount the owned
# address while it runs and calls client.syncFromEas({ addresses: [managed] }), which reads every
# seed that account attested. The database is kept, so values a failed update left unsent are
# deleted first, or the next patch would send them. An update sent in parts resumes from the parts
# recorded, as a Post does; its key reads `sealed` once the last part attested a property of the
# Post, `partial` before that. The head check and the Unpublish refusal are in src/update.js.
#
# A request body past 160 MiB is a 413: Seed refuses more than 100 MiB of files, 134 MiB as base64.
#
# /anchor makes a Publish's preserved copy (permapress 0264) with Seed 0.8.2's anchorArchive:
# it finds the run's Publish under its nonce key, waits for every attestation the
# ManagedAccount made in that transaction (expectedAttestations), bags it as of the latest
# of those attestations' timeCreated on the EAS indexer (Seed reads "as of" in the indexer's
# clock, seconds behind the block's on easscan), and stops without anchoring when the seed or Version is revoked (src/anchor.js). Django
# keeps the anchor's state and retries. The anchor schema is registered on OP Sepolia; on the
# twin, seed-protocol's schemas/base-schemas.json registers it at `twin:up`. Without it the
# answer is { outcome: stopped, reason: schema_missing }.
#
# Tests: `npm test` (node --test).
#
# Several accounts at once: `node scripts/overlap.mjs` publishes for three accounts through one
# container on seed-protocol's twin and checks every Post landed once, from its own account, with
# its own content. Uploads go to a stand-in, so nothing reaches Arweave; its header has the setup.
# `--memory` measures the peak at 1 CPU and 2 GB (2026-12-27, MB):
#   bag (MiB)       0    1    4    5    6    8    25
#   one at a time   276  306  460  473  554  561  1291
#   three at once   275  322  675  749  863  861  1677
# Django's LARGE_BAG_BYTES (4 MiB) is the largest that stays under 700 MB with three at once; it
# sends larger bags one at a time. Two things it depends on:
#   - viem 2.58.0 or later. A bundler can put several accounts' UserOps in one transaction, and
#     older ones never answer the third wait for the same receipt (test/sharedReceipt.test.js).
#   - seed-gateway-proxy keeps idle connections open for 300 s. Signing a large file holds this
#     process for longer than Node's default 5 s, and the upload then goes out on a closed
#     connection that an earlier publish left behind.
# It doesn't cover /anchor, which has not been measured beside publishes.
#
# Local Seed SDK: `just seed-sdk-link` builds ../seed-protocol-sdk, packs every
# @seedprotocol package this service reaches into vendor/ (git-ignored) and rebuilds
# the image. `just seed-sdk-unlink` puts the npm versions back; `just seed-sdk-check`
# fails while linked. The Dockerfiles always copy vendor/ (empty when unlinked).
