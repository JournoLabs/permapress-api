import { test } from 'node:test'
import assert from 'node:assert/strict'
import { publishErrorResponse } from '../src/errors.js'

test('an Item.create validation error is the bag’s fault: 422 with the problems', () => {
  const err = new Error('Cannot create Post: datePublished: Post has no property "datePublished"')
  err.name = 'ItemCreateValidationError'
  err.problems = [
    { property: 'datePublished', code: 'unknown_property', message: 'Post has no property "datePublished"' },
  ]
  assert.deepEqual(publishErrorResponse(err), {
    status: 422,
    body: {
      error: 'Cannot create Post: datePublished: Post has no property "datePublished"',
      problems: [
        { property: 'datePublished', code: 'unknown_property', message: 'Post has no property "datePublished"' },
      ],
    },
  })
})

test('the SDK’s own class is recognised', async () => {
  const { ItemCreateValidationError } = await import('@seedprotocol/sdk')
  const err = new ItemCreateValidationError('Post', [
    { property: 'slug', code: 'pattern', message: 'slug does not match its pattern' },
  ])
  const { status, body } = publishErrorResponse(err)
  assert.equal(status, 422)
  assert.equal(body.error, 'Cannot create Post: slug: slug does not match its pattern')
  assert.equal(body.problems.length, 1)
})

test('anything else stays a 500 with its message', () => {
  assert.deepEqual(publishErrorResponse(new Error('Publish did not start')), {
    status: 500,
    body: { error: 'Publish did not start' },
  })
  assert.deepEqual(publishErrorResponse('boom'), { status: 500, body: { error: 'boom' } })
})

// Shaped as Seed 0.7.13's EasSchemasNotRegisteredError. The class itself can't be imported here:
// @seedprotocol/publish's root pulls in eas-sdk's ESM build, which Node can't load (UPSTREAM #5).
function schemasNotRegistered(missing) {
  const err = new Error(`EAS schemas are not registered: ${missing.join(', ')}`)
  err.name = 'EasSchemasNotRegisteredError'
  err.code = 'EAS_SCHEMAS_NOT_REGISTERED'
  err.missing = missing
  return err
}

test('missing EAS schemas: 409 that says how the owner registers them', () => {
  const err = schemasNotRegistered(['string word_count'])
  assert.deepEqual(publishErrorResponse(err), {
    status: 409,
    body: {
      error:
        'This post needs EAS schemas that aren’t registered on this chain yet (string word_count). Pause the feed and Turn on again to register them.',
      code: 'EAS_SCHEMAS_NOT_REGISTERED',
      missing: ['string word_count'],
    },
  })
})

test('missing EAS schemas are matched by code, as the actor context holds them', () => {
  const err = { code: 'EAS_SCHEMAS_NOT_REGISTERED', missing: ['string alt', 'string word_count'] }
  const { status, body } = publishErrorResponse(err)
  assert.equal(status, 409)
  assert.deepEqual(body.missing, ['string alt', 'string word_count'])
  assert.match(body.error, /\(string alt, string word_count\)/)
})

test('a key Seed refuses is a 409 that tells the owner to Pause and Turn on again', () => {
  const err = new Error('run enrollPublishAutomation again')
  err.code = 'MODULAR_SIGNER_ACTIVATION_FAILED'
  const { status, body } = publishErrorResponse(err)
  assert.equal(status, 409)
  assert.equal(body.code, 'MODULAR_SIGNER_ACTIVATION_FAILED')
  assert.match(body.error, /Pause the feed and Turn on again/)
  assert.doesNotMatch(body.error, /enrollPublishAutomation/)
})

test('every PublishServiceUnreachableError code says whether anything went out', async () => {
  const { PublishServiceUnreachableError } = await import('@seedprotocol/publish')
  const url = 'https://bundler.example/rpc'
  const upload = publishErrorResponse(
    new PublishServiceUnreachableError('UPLOAD_SERVICE_UNREACHABLE', url, undefined, new Error('ECONNRESET')),
  )
  assert.equal(upload.status, 503)
  assert.equal(upload.body.code, 'UPLOAD_SERVICE_UNREACHABLE')
  assert.match(upload.body.error, /nothing was published/)
  for (const code of ['BUNDLER_UNREACHABLE', 'RPC_UNREACHABLE']) {
    const before = publishErrorResponse(new PublishServiceUnreachableError(code, url, false, null))
    assert.equal(before.status, 503)
    assert.equal(before.body.outcome, undefined)
    for (const userOpSent of [true, undefined]) {
      const after = publishErrorResponse(new PublishServiceUnreachableError(code, url, userOpSent, null))
      assert.equal(after.status, 502)
      assert.equal(after.body.code, code)
      assert.equal(after.body.outcome, 'unknown')
      assert.match(after.body.error, /Try again checks the chain/)
      assert.doesNotMatch(after.body.error, /bundler\.example/)
    }
  }
})

test('a restored run’s PublishServiceUnreachableError (plain JSON) still counts', () => {
  const { status, body } = publishErrorResponse({
    name: 'PublishServiceUnreachableError',
    code: 'RPC_UNREACHABLE',
    url: 'https://rpc.example',
    userOpSent: false,
  })
  assert.equal(status, 503)
  assert.equal(body.code, 'RPC_UNREACHABLE')
})

test('GAS_ESTIMATE_UNAVAILABLE sent nothing: 503 with its code', async () => {
  const { PublishGasError } = await import('@seedprotocol/publish')
  const { status, body } = publishErrorResponse(
    new PublishGasError('estimate timed out', 'GAS_ESTIMATE_UNAVAILABLE', '0x00000000000000000000000000000000000000bb'),
  )
  assert.equal(status, 503)
  assert.equal(body.code, 'GAS_ESTIMATE_UNAVAILABLE')
  assert.match(body.error, /nothing was sent/)
})
