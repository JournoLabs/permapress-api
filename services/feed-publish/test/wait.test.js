import { test } from 'node:test'
import assert from 'node:assert/strict'
import { waitForPublishDone, waitTimesFromEnv } from '../src/wait.js'

/** A stand-in for the publish actor: emits the given snapshots in order after subscribe. */
function fakeActor(snapshots) {
  let current = { value: 'checking', status: 'active', context: {} }
  return {
    getSnapshot: () => current,
    subscribe({ next }) {
      let stopped = false
      queueMicrotask(() => {
        for (const snap of snapshots) {
          if (stopped) return
          current = { status: 'active', context: {}, ...snap }
          next(current)
        }
      })
      return { unsubscribe: () => (stopped = true) }
    },
  }
}

test('success resolves', async () => {
  const snap = await waitForPublishDone(fakeActor([{ value: 'success', status: 'done' }]), 'L1', 1000)
  assert.equal(snap.value, 'success')
})

test('a PublishNonceKeyError in checking reaches the caller whole', async () => {
  const error = Object.assign(new Error('spent'), { name: 'PublishNonceKeyError', code: 'NONCE_KEY_SPENT' })
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'failure', context: { error } }]), 'L1', 1000),
    (err) => err === error,
  )
})

test('attestationOutcomeUnknown is an end, with the SDK’s error when it has one', async () => {
  const error = Object.assign(new Error('attempt open'), {
    name: 'AttestationOutcomeUnknownError',
    code: 'ATTESTATION_OUTCOME_UNKNOWN',
  })
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'attestationOutcomeUnknown', context: { error } }]), 'L1', 1000),
    (err) => err === error,
  )
})

test('attestationOutcomeUnknown without a typed error still carries the code', async () => {
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'attestationOutcomeUnknown', context: {} }]), 'L1', 1000),
    (err) => err.code === 'ATTESTATION_OUTCOME_UNKNOWN',
  )
})

test('other failures stay flat', async () => {
  const error = Object.assign(new Error('bundler said no'), { code: 'SOMETHING_ELSE' })
  await assert.rejects(
    waitForPublishDone(
      fakeActor([{ value: 'attestationFailureRecoverable', context: { error } }]),
      'L1',
      1000,
    ),
    (err) => err !== error && err.message === 'bundler said no' && err.code === undefined,
  )
})

test('a publish that never ends times out', async () => {
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'creatingAttestations' }]), 'L1', 20),
    /timed out after 0.02s in creatingAttestations/,
  )
})

/** Emits each snapshot after its delay in ms, as parts landing over time would. */
function timedActor(steps) {
  let current = { value: 'checking', status: 'active', context: {} }
  return {
    getSnapshot: () => current,
    subscribe({ next }) {
      const timers = []
      let at = 0
      for (const [delay, snap] of steps) {
        at += delay
        timers.push(setTimeout(() => {
          current = { status: 'active', context: {}, ...snap }
          next(current)
        }, at))
      }
      return { unsubscribe: () => timers.forEach(clearTimeout) }
    },
  }
}

test('each part recorded gives the publish another timeoutMs', async () => {
  const sending = (partsSent) => ({ value: 'creatingAttestations', context: { partsSent, expectedParts: 3 } })
  const snap = await waitForPublishDone(
    timedActor([
      [0, sending(0)],
      [30, sending(1)],
      [30, sending(2)],
      [30, { value: 'success', status: 'done' }],
    ]),
    'L1',
    50,
    1000,
  )
  assert.equal(snap.value, 'success')
})

test('parts landing never extend the wait past maxMs', async () => {
  const sending = (partsSent) => ({ value: 'creatingAttestations', context: { partsSent } })
  await assert.rejects(
    waitForPublishDone(
      timedActor([
        [0, sending(0)],
        [30, sending(1)],
        [30, sending(2)],
        [30, sending(3)],
        [30, { value: 'success', status: 'done' }],
      ]),
      'L1',
      50,
      80,
    ),
    /timed out after 0.08s in creatingAttestations/,
  )
})

test('a service that didn’t respond reaches the caller with its code', async () => {
  const error = Object.assign(new Error('no answer'), {
    name: 'PublishServiceUnreachableError',
    code: 'BUNDLER_UNREACHABLE',
    userOpSent: true,
  })
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'attestationFailureRecoverable', context: { error } }]), 'L1', 1000),
    (err) => err === error,
  )
})

test('a key signer failure reaches the caller whole, code and all', async () => {
  const error = Object.assign(new Error('The key signer is unavailable: HTTP 503'), {
    name: 'SignerUnavailable',
    code: 'KEY_SIGNER_UNAVAILABLE',
  })
  await assert.rejects(
    waitForPublishDone(fakeActor([{ value: 'failure', context: { error } }]), 'L1', 1000),
    (err) => err === error,
  )
})

test('wait times come from env, with the defaults where unset or empty', () => {
  const defaults = { waitMs: 240_000, maxWaitMs: 285_000 }
  assert.deepEqual(waitTimesFromEnv({}), defaults)
  assert.deepEqual(waitTimesFromEnv({ FEED_PUBLISH_WAIT_MS: '', FEED_PUBLISH_MAX_WAIT_MS: ' ' }), defaults)
  assert.deepEqual(
    waitTimesFromEnv({ FEED_PUBLISH_WAIT_MS: '1000', FEED_PUBLISH_MAX_WAIT_MS: ' 2000 ' }),
    { waitMs: 1000, maxWaitMs: 2000 },
  )
})

test('a wait time that isn’t a usable number of ms throws naming its variable', () => {
  for (const name of ['FEED_PUBLISH_WAIT_MS', 'FEED_PUBLISH_MAX_WAIT_MS']) {
    for (const value of ['240s', 'NaN', '0', '-1', '1.5', 'Infinity', '3000000000']) {
      assert.throws(() => waitTimesFromEnv({ [name]: value }), new RegExp(`^Error: ${name} must be`), value)
    }
  }
})
