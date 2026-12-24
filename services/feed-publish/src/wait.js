/**
 * Follows the publish actor PublishManager.createPublish returned until it ends. Kept out of
 * index.js, which starts the server on import, so tests can drive it with a fake actor.
 */
import {
  isAttestationOutcomeUnknown,
  isGasEstimateUnavailable,
  isPublishNonceKeyError,
  isSchemasNotRegistered,
  isServiceUnreachable,
  isSessionKeyRefused,
  signerErrorCode,
} from './errors.js'

// The longest delay setTimeout takes; a longer one fires at once, as NaN does.
const MAX_TIMER_MS = 2 ** 31 - 1

function waitMs(env, name, fallback) {
  const raw = env[name]?.trim()
  if (!raw) return fallback
  const ms = Number(raw)
  if (!Number.isInteger(ms) || ms <= 0 || ms > MAX_TIMER_MS) {
    throw new Error(`${name} must be a whole number of milliseconds from 1 to ${MAX_TIMER_MS}, got "${raw}"`)
  }
  return ms
}

/**
 * How long a publish waits (see index.js), from env; the defaults where a variable is unset or
 * empty. Throws naming a variable that isn't a usable time.
 */
export function waitTimesFromEnv(env = process.env) {
  return {
    waitMs: waitMs(env, 'FEED_PUBLISH_WAIT_MS', 240_000),
    maxWaitMs: waitMs(env, 'FEED_PUBLISH_MAX_WAIT_MS', 285_000),
  }
}

function stateLabel(value) {
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function stateKey(value) {
  return typeof value === 'string' ? value : value && typeof value === 'object'
    ? Object.keys(value)[0]
    : ''
}

export function publishError(snap) {
  const ctx = snap.context || {}
  const err = ctx.error || snap.error || ctx.errorStep || 'Publish failed'
  if (typeof err === 'string') return err
  // viem errors carry the useful part in shortMessage/details; Node's fetch puts the
  // network failure (host, code) in cause and says only "fetch failed".
  const detail = err?.details ? `: ${String(err.details).trim()}` : ''
  const cause = err?.cause
  const why = cause
    ? ` (${[cause.host, cause.code, cause.message].filter(Boolean).join(': ')})`
    : ''
  return `${err?.shortMessage || err?.message || String(err)}${detail}${why}`
}

/** Seed's typed errors that reach the response whole, so it can say what happened. */
function keepsItsType(err) {
  return (
    isSchemasNotRegistered(err) ||
    isSessionKeyRefused(err) ||
    isPublishNonceKeyError(err) ||
    isAttestationOutcomeUnknown(err) ||
    isServiceUnreachable(err) ||
    isGasEstimateUnavailable(err) ||
    Boolean(signerErrorCode(err))
  )
}

function outcomeUnknownError(snap) {
  const err = new Error(publishError(snap))
  err.name = 'AttestationOutcomeUnknownError'
  err.code = 'ATTESTATION_OUTCOME_UNKNOWN'
  return err
}

/**
 * Resolves with the final snapshot, or rejects with why the publish ended. It times out `timeoutMs`
 * after it starts, or after the last rise in `partsSent` (Seed 0.8.4) while a split publish's parts
 * land, but never later than `maxMs` after it starts.
 */
export function waitForPublishDone(proc, seedLocalId, timeoutMs, maxMs = timeoutMs) {
  return new Promise((resolve, reject) => {
    const start = Date.now()
    const elapsed = () => `${((Date.now() - start) / 1000).toFixed(1)}s`
    let lastState = null
    let lastParts = null
    let sub = null
    let timer = null
    const finish = (fn, arg) => {
      clearTimeout(timer)
      sub?.unsubscribe()
      fn(arg)
    }
    const armTimer = () => {
      clearTimeout(timer)
      const deadline = Math.min(Date.now() + timeoutMs, start + Math.max(maxMs, timeoutMs))
      timer = setTimeout(() => {
        finish(reject, new Error(
          `Publish timed out after ${(deadline - start) / 1000}s in ${lastState ?? 'no state'}`,
        ))
      }, Math.max(0, deadline - Date.now()))
    }
    armTimer()
    const onSnapshot = (snap) => {
      const state = stateLabel(snap.value)
      if (state !== lastState) {
        // Where a publish is is the first question when one stalls.
        console.log(`feed-publish ${seedLocalId} ${elapsed()} → ${state}`)
        lastState = state
      }
      const parts = snap.context?.partsSent
      if (typeof parts === 'number') {
        if (lastParts !== null && parts > lastParts) {
          const of = snap.context?.expectedParts
          console.log(`feed-publish ${seedLocalId} ${elapsed()} part ${parts}${of ? ` of ${of}` : ''} recorded`)
          armTimer()
        }
        lastParts = parts
      }
      const key = stateKey(snap.value)
      const typed = [snap.context?.error, snap.error].find(keepsItsType)
      if (key === 'attestationOutcomeUnknown') {
        // Seed 0.8.1 waits here for a retry that only re-reads the chain. Try again in Runs does
        // that through the run's nonce key, so this is an end with its own outcome.
        finish(reject, isAttestationOutcomeUnknown(typed) ? typed : outcomeUnknownError(snap))
      } else if (/failure|error/i.test(key) || snap.status === 'error') {
        // Seed ends some failures in a recoverable state (e.g.
        // attestationFailureRecoverable) that waits for a manual retry. Try again
        // in Runs is our retry, so treat any failure state as the end.
        finish(reject, typed ?? new Error(publishError(snap)))
      } else if (key === 'success' || snap.status === 'done') {
        finish(resolve, snap)
      }
    }
    sub = proc.subscribe({
      next: onSnapshot,
      error: (err) => finish(reject, err instanceof Error ? err : new Error(String(err))),
    })
    onSnapshot(proc.getSnapshot())
  })
}
