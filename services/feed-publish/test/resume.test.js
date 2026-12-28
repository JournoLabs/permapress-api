import { test } from 'node:test'
import assert from 'node:assert/strict'
import { earlierPostLocalId, startPublish, stopRestoredRuns } from '../src/resume.js'

const SENDER = '0x00000000000000000000000000000000000000Bb'
const OTHER = '0x00000000000000000000000000000000000000cc'

class FakeItem {
  static created = []
  static found = new Map()
  constructor(seedLocalId, bag) {
    this.seedLocalId = seedLocalId
    this.bag = bag
  }
  static async create(bag) {
    const item = new FakeItem(`new${FakeItem.created.length}`, bag)
    FakeItem.created.push(item)
    return item
  }
  static async find({ seedLocalId }) {
    return FakeItem.found.get(seedLocalId)
  }
}

const partKey = (nonceKey, part) => BigInt(`${nonceKey.length}${part}`)

function attempts(rows) {
  const asked = []
  const find = async (key) => {
    asked.push(key)
    return rows
  }
  return { find, asked }
}

function manager({ running, blocker = 'none', settle } = {}) {
  const calls = []
  return {
    calls,
    getPublish: (id) => running?.[id],
    publishBlocker: async () => blocker,
    settleAttestationAttempt: async (id, publisher) => {
      calls.push(['settle', id, publisher])
      return settle ?? { status: 'settled' }
    },
    createPublish: async (item, address, wallet, options) => {
      calls.push(['create', item.seedLocalId, address, options.nonceKey])
      return { started: item.seedLocalId }
    },
  }
}

function start(m, rows, extra = {}) {
  FakeItem.created = []
  return startPublish({
    manager: m,
    Item: FakeItem,
    findAttempts: attempts(rows).find,
    partKey,
    managedAddress: SENDER,
    propertyBag: { title: 'T' },
    nonceKey: 'run:7:1',
    wallet: {},
    options: { nonceKey: 'run:7:1' },
    ...extra,
  })
}

test('part 1’s rows name the Post, matched on the sender in any case', async () => {
  const { find, asked } = attempts([
    { sender: OTHER, seedLocalId: 'other' },
    { sender: SENDER.toLowerCase(), seedLocalId: 'post1' },
  ])
  const id = await earlierPostLocalId({ findAttempts: find, partKey, nonceKey: 'run:7:1', sender: SENDER })
  assert.equal(id, 'post1')
  assert.deepEqual(asked, ['71'])
})

test('nothing sent under the key: a new Post from the bag', async () => {
  const m = manager()
  const out = await start(m, [])
  assert.equal(out.resumed, false)
  assert.equal(out.item.seedLocalId, 'new0')
  assert.deepEqual(out.item.bag, { modelName: 'Post', title: 'T' })
  assert.deepEqual(m.calls, [['create', 'new0', SENDER, 'run:7:1']])
})

test('rows under the key from another sender start a new Post', async () => {
  const out = await start(manager(), [{ sender: OTHER, seedLocalId: 'post1' }])
  assert.equal(out.resumed, false)
})

test('a key part 1 went out under continues the same Post, never a new one', async () => {
  FakeItem.found.set('post1', new FakeItem('post1'))
  const m = manager()
  const out = await start(m, [{ sender: SENDER, seedLocalId: 'post1' }])
  assert.equal(out.resumed, true)
  assert.equal(out.existing, false)
  assert.equal(FakeItem.created.length, 0)
  assert.deepEqual(m.calls, [['create', 'post1', SENDER, 'run:7:1']])
})

test('a run of the Post still going here is waited on, not started again', async () => {
  FakeItem.found.set('post1', new FakeItem('post1'))
  const run = { getSnapshot: () => ({ status: 'active' }) }
  const m = manager({ running: { post1: run } })
  const out = await start(m, [{ sender: SENDER, seedLocalId: 'post1' }])
  assert.equal(out.proc, run)
  assert.equal(out.existing, true)
  assert.deepEqual(m.calls, [])
})

test('a settled run of the Post is replaced by a new one under the key', async () => {
  FakeItem.found.set('post1', new FakeItem('post1'))
  const run = { getSnapshot: () => ({ status: 'stopped' }) }
  const out = await start(manager({ running: { post1: run } }), [{ sender: SENDER, seedLocalId: 'post1' }])
  assert.deepEqual(out.proc, { started: 'post1' })
})

test('an open attempt is settled from the chain before the publish starts', async () => {
  FakeItem.found.set('post1', new FakeItem('post1'))
  const m = manager({ blocker: 'attempt_open' })
  await start(m, [{ sender: SENDER, seedLocalId: 'post1' }])
  assert.deepEqual(m.calls, [
    ['settle', 'post1', SENDER],
    ['create', 'post1', SENDER, 'run:7:1'],
  ])
})

test('an attempt the chain can’t settle is an unknown outcome, and nothing starts', async () => {
  FakeItem.found.set('post1', new FakeItem('post1'))
  const m = manager({ blocker: 'attempt_open', settle: { status: 'unknown', reason: 'rpc' } })
  await assert.rejects(
    start(m, [{ sender: SENDER, seedLocalId: 'post1' }]),
    (err) => err.code === 'ATTESTATION_OUTCOME_UNKNOWN',
  )
  assert.equal(m.calls.some(([c]) => c === 'create'), false)
})

test('a Post the rows name but the database lacks is an error, not a new Post', async () => {
  FakeItem.found.delete('gone')
  await assert.rejects(start(manager(), [{ sender: SENDER, seedLocalId: 'gone' }]), /gone .* isn't in/)
  assert.equal(FakeItem.created.length, 0)
})

test('restored runs are stopped once restore ends', () => {
  const stopped = []
  const m = {
    getService: () => ({
      getSnapshot: () => ({ context: { publishProcesses: new Map([['a', {}], ['b', {}]]) } }),
    }),
    stopPublish: (id) => stopped.push(id),
  }
  assert.deepEqual(stopRestoredRuns(m), ['a', 'b'])
  assert.deepEqual(stopped, ['a', 'b'])
})

test('a stand-in is made as an Identity, whatever the bag says', async () => {
  const out = await start(manager(), [], {
    modelName: 'Identity',
    propertyBag: { displayName: 'Jane Doe', keptFor: '0xpub', modelName: 'Post' },
    nonceKey: 'stand-in:3:1',
    options: { nonceKey: 'stand-in:3:1' },
  })
  assert.deepEqual(out.item.bag, {
    displayName: 'Jane Doe',
    keptFor: '0xpub',
    modelName: 'Identity',
  })
})

test('a second try of a stand-in continues the Identity the first one sent', async () => {
  const sent = new FakeItem('identity1', {})
  FakeItem.found.set('identity1', sent)
  const m = manager()
  const out = await start(m, [{ sender: SENDER, seedLocalId: 'identity1' }], {
    modelName: 'Identity',
    nonceKey: 'stand-in:3:1',
    options: { nonceKey: 'stand-in:3:1' },
  })
  assert.equal(out.item, sent)
  assert.equal(FakeItem.created.length, 0)
  assert.deepEqual(m.calls, [['create', 'identity1', SENDER, 'stand-in:3:1']])
})
