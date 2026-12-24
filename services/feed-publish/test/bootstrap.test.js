import { test } from 'node:test'
import assert from 'node:assert/strict'
import { bootstrapOnce } from '../src/bootstrap.js'

test('callers during and after a bootstrap share the one run', async () => {
  let runs = 0
  let finish
  const ensure = bootstrapOnce(async () => {
    runs += 1
    await new Promise((resolve) => (finish = resolve))
  })
  let secondDone = false
  const first = ensure()
  const second = ensure().then(() => (secondDone = true))
  await new Promise(setImmediate)
  assert.equal(secondDone, false, 'the second caller waits for the bootstrap to finish')
  finish()
  await Promise.all([first, second])
  await ensure()
  assert.equal(runs, 1)
})

test('a failed bootstrap fails everyone waiting, and the next call tries again', async () => {
  let runs = 0
  const ensure = bootstrapOnce(async () => {
    runs += 1
    await new Promise(setImmediate)
    if (runs === 1) throw new Error('gateway down')
  })
  const failed = await Promise.allSettled([ensure(), ensure()])
  assert.deepEqual(failed.map((r) => r.reason?.message), ['gateway down', 'gateway down'])
  assert.equal(runs, 1)
  await Promise.all([ensure(), ensure()])
  assert.equal(runs, 2)
})
