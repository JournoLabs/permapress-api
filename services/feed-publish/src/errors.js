/**
 * HTTP status and body for an error thrown while publishing a property bag.
 *
 * Seed 0.7.4's Item.create throws ItemCreateValidationError before writing anything when the
 * bag has a key the Post model lacks or a value that breaks its rules. That is the bag's
 * fault, not this server's: 422, with the SDK's message (it names each field) and its
 * problem list. Matched by name so a second copy of the SDK's class still counts.
 */
export function publishErrorResponse(err) {
  const message = err instanceof Error ? err.message : String(err)
  // The key signer (src/remoteSigner.js) signs before anything it signs is sent, so a signer that
  // didn't answer or hit its hourly limit published nothing, and Try again sends it again under the
  // run's key. A key it no longer has was disabled when the grant was renewed or revoked.
  const signerCode = signerErrorCode(err)
  // The signer's policy refused the UserOp (permapress 0319). Over the hour's spending budget, a
  // later hour publishes it; any other rule refuses the same UserOp again, and the signer's alarm
  // has already gone to support.
  if (signerCode === 'KEY_SIGNER_REFUSED') {
    const { rule } = signerError(err)
    if (rule === 'policy_budget') {
      return {
        status: 503,
        body: {
          error: 'This feed reached the hourly spending limit, so nothing was published. Try again after the hour.',
          code: signerCode,
          rule,
        },
      }
    }
    return {
      status: 422,
      body: {
        error: 'The key signer refused this publish. Support has been alerted.',
        code: signerCode,
        rule,
      },
    }
  }
  if (signerCode === 'KEY_SIGNER_KEY_GONE') {
    return {
      status: 409,
      body: {
        error: 'This feed’s publish automation needs renewing. Pause the feed and Turn on again to renew it.',
        code: signerCode,
      },
    }
  }
  if (signerCode) {
    return {
      status: 503,
      body: {
        error:
          signerCode === 'KEY_SIGNER_RATE_LIMITED'
            ? 'This feed reached its hourly signing limit, so nothing was published. Try again after the hour.'
            : 'Publishing couldn’t reach the key signer, so nothing was published. Try again sends it again.',
        code: signerCode,
      },
    }
  }
  // The session key can't register EAS schemas, and Seed checks before any UserOp. Turn on
  // registers them with the owner's wallet; the wording matches index.js's executor 409.
  if (isSchemasNotRegistered(err)) {
    const missing = err.missing.join(', ')
    return {
      status: 409,
      body: {
        error: `This post needs EAS schemas that aren’t registered on this chain yet (${missing}). Pause the feed and Turn on again to register them.`,
        code: err.code,
        missing: err.missing,
      },
    }
  }
  // Seed 0.8.0 stops before sending when the key isn't approved for the configured executor. The
  // SDK's message tells a developer to run enrollPublishAutomation; Turn on is that for an owner.
  if (isSessionKeyRefused(err)) {
    return {
      status: 409,
      body: {
        error:
          'This feed’s publish automation needs renewing. Pause the feed and Turn on again to renew it.',
        code: err.code,
      },
    }
  }
  // Seed 0.8.3: the wallet sent without the run's key (buildAutomationWallet lost
  // seedAccountNonce). Our wiring bug like NONCE_KEY_NOT_PINNED, but the transaction went out, and
  // the unused key wouldn't stop a Try again from landing a second Post. `needs_check` makes
  // Django hold the run for a person, with the hash to check.
  if (err?.code === 'NONCE_KEY_UNUSED') {
    const transactionHash = typeof err.transactionHash === 'string' ? err.transactionHash : undefined
    return {
      status: 500,
      body: {
        outcome: 'needs_check',
        error: `This post went out without its run’s nonce key${transactionHash ? ` in transaction ${transactionHash}` : ''}, so a Try again could publish it twice.`,
        code: err.code,
        ...(transactionHash ? { transactionHash } : {}),
      },
    }
  }
  // A key that's spent is answered in nonceKey.js with what landed. The other two mean this
  // server isn't wired the way Seed needs (buildAutomationWallet's pinned wallet, a publish
  // through the Seed contract), which no owner can fix.
  if (isPublishNonceKeyError(err)) {
    return {
      status: isNonceKeySpent(err) ? 409 : 500,
      body: { error: message, code: err.code },
    }
  }
  // Seed 0.8.1 stops here when it can't tell whether an earlier send landed. The run's nonce key
  // settles that on Try again, so it isn't reported as a failure of the post.
  if (isAttestationOutcomeUnknown(err)) {
    return {
      status: 502,
      body: {
        error:
          'We can’t tell whether this post was published. Try again checks the chain before publishing.',
        code: err.code,
        outcome: 'unknown',
      },
    }
  }
  // Seed 0.8.4: a request in the publish got no response. Nothing failed on chain; what Try again
  // does depends on whether the UserOp went out, which the run's nonce key settles either way.
  if (isServiceUnreachable(err)) {
    const service = SERVICE_NAMES[err.code]
    if (err.code === 'UPLOAD_SERVICE_UNREACHABLE' || err.userOpSent === false) {
      return {
        status: 503,
        body: {
          error: `Publishing couldn’t reach the ${service}, so nothing was published. Try again sends it again.`,
          code: err.code,
        },
      }
    }
    return {
      status: 502,
      body: {
        error: `Publishing lost touch with the ${service} after sending, so this post may have been published. Try again checks the chain before publishing.`,
        code: err.code,
        outcome: 'unknown',
      },
    }
  }
  // Seed 0.8.4 stops before sending when the node can't estimate gas (a timeout or a rate limit).
  if (isGasEstimateUnavailable(err)) {
    return {
      status: 503,
      body: {
        error: 'The chain couldn’t estimate this post’s gas, so nothing was sent. Try again in a few minutes.',
        code: err.code,
      },
    }
  }
  if (err?.name === 'ItemCreateValidationError' && Array.isArray(err.problems)) {
    return {
      status: 422,
      body: {
        error: message,
        problems: err.problems.map(({ property, code, message: detail }) => ({
          property,
          code,
          message: detail,
        })),
      },
    }
  }
  return { status: 500, body: { error: message } }
}

/**
 * Seed 0.7.13's EasSchemasNotRegisteredError, matched by code so a second copy of the class, or
 * the error as the publish actor's context holds it, still counts.
 */
export function isSchemasNotRegistered(err) {
  return err?.code === 'EAS_SCHEMAS_NOT_REGISTERED' && Array.isArray(err.missing)
}

/** A grant with no recorded executor gets past index.js's 409 and is refused here (Seed 0.8.0). */
export function isSessionKeyRefused(err) {
  return err?.code === 'MODULAR_SIGNER_ACTIVATION_FAILED'
}

const NONCE_KEY_CODES = new Set([
  'NONCE_KEY_NOT_PINNED',
  'NONCE_KEY_DIRECT_EAS',
  'NONCE_KEY_SPENT',
  'NONCE_KEY_UNUSED',
])

/**
 * Seed 0.8.1's PublishNonceKeyError, matched by code like the others. Thrown in `checking`, except
 * 0.8.3's NONCE_KEY_UNUSED, thrown once the send returns.
 */
export function isPublishNonceKeyError(err) {
  return NONCE_KEY_CODES.has(err?.code)
}

/** A UserOp already landed under the key: findPublishByNonceKey says whether it attested. */
export function isNonceKeySpent(err) {
  return err?.code === 'NONCE_KEY_SPENT'
}

/** Seed 0.8.1's AttestationOutcomeUnknownError, or the end state waitForPublishDone gives it. */
export function isAttestationOutcomeUnknown(err) {
  return err?.code === 'ATTESTATION_OUTCOME_UNKNOWN'
}

const SERVICE_NAMES = {
  BUNDLER_UNREACHABLE: 'bundler',
  RPC_UNREACHABLE: 'chain’s RPC',
  UPLOAD_SERVICE_UNREACHABLE: 'Arweave upload service',
}

/** Seed 0.8.4's PublishServiceUnreachableError, by name and code (its JSON form after a restore too). */
export function isServiceUnreachable(err) {
  return err?.name === 'PublishServiceUnreachableError' && Object.hasOwn(SERVICE_NAMES, err?.code)
}

/** Seed 0.8.4's PublishGasError GAS_ESTIMATE_UNAVAILABLE: nothing was sent. */
export function isGasEstimateUnavailable(err) {
  return err?.code === 'GAS_ESTIMATE_UNAVAILABLE'
}

const SIGNER_CODES = new Set([
  'KEY_SIGNER_UNAVAILABLE',
  'KEY_SIGNER_RATE_LIMITED',
  'KEY_SIGNER_KEY_GONE',
  'KEY_SIGNER_REFUSED',
])

/** A key signer error, on the error or in its cause chain (Seed's actor may wrap it). */
export function signerError(err) {
  for (let e = err, depth = 0; e && typeof e === 'object' && depth < 5; e = e.cause, depth++) {
    if (SIGNER_CODES.has(e.code)) return e
  }
  return undefined
}

/** A key signer error's code, on the error or in its cause chain. */
export function signerErrorCode(err) {
  return signerError(err)?.code
}
