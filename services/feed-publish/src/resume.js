/**
 * Seed 0.8.4 finishes a split publish from a later process when every try of a run uses the same
 * Seed database (Seed's docs/PUBLISHING.md, "Resuming a publish on a server"). Parts are matched to
 * the `publish_attempts` rows recorded under the run's key, so a try must continue the Post item
 * the first one created: a new item would be a new Seed, and its part 1 would find the key spent.
 *
 * Seed's recipe registers one publish wallet before restore and lets restore finish the run. That
 * fits a process per job. feed-publish is one process for every ManagedAccount, holding no session
 * key until Django sends one, and a registered wallet claims every unsealed draft in the database
 * for its address. So restored runs are stopped once restore ends (`stopRestoredRuns`), which
 * records them `interrupted`, and the next try's `createPublish` under the same key goes on from
 * the parts recorded, with that request's wallet and data-item signer.
 */

/**
 * The Post a try under `nonceKey` from `sender` continues, or undefined when nothing was sent under
 * the key from this database. Read from the attempts recorded under part 1's EntryPoint key: every
 * try that sent anything sent part 1 first, and a row names the item that published it.
 */
export async function earlierPostLocalId({ findAttempts, partKey, nonceKey, sender }) {
  const rows = await findAttempts(partKey(nonceKey, 1).toString())
  const from = sender.toLowerCase()
  // A grant moved to another ManagedAccount starts the key over on the new sender.
  const row = rows.find((r) => typeof r.sender === 'string' && r.sender.toLowerCase() === from)
  return row?.seedLocalId
}

/**
 * Stops every run restore brought back. Each is recorded `interrupted`, so the next try under its key
 * resumes it with that request's wallet. Restore has ended once `ready()` resolves.
 */
export function stopRestoredRuns(manager) {
  const runs = manager.getService().getSnapshot().context.publishProcesses
  const ids = [...runs.keys()]
  for (const seedLocalId of ids) manager.stopPublish(seedLocalId)
  return ids
}

export function outcomeUnknown(seedLocalId, reason) {
  const err = new Error(
    `An earlier send of ${seedLocalId}'s publish may have landed and the chain can't say (${reason ?? 'unknown'}).`,
  )
  err.name = 'AttestationOutcomeUnknownError'
  err.code = 'ATTESTATION_OUTCOME_UNKNOWN'
  return err
}

/**
 * The Item to publish under the run's key and the publish actor for it. A try under a key something
 * was already sent under continues that Post; otherwise a new Post is made from `propertyBag`, so a
 * map edited after a try that sent nothing still applies. With `modelName` Identity it is a stand-in,
 * under a key of its own, by the same rules.
 *
 * `existing: true` when the actor is a run of the Post already going in this process, which the
 * caller waits on instead of starting another.
 */
export async function startPublish({
  manager,
  Item,
  findAttempts,
  partKey,
  managedAddress,
  modelName = 'Post',
  propertyBag,
  nonceKey,
  wallet,
  options,
}) {
  const earlierId = await earlierPostLocalId({
    findAttempts,
    partKey,
    nonceKey,
    sender: managedAddress,
  })

  if (!earlierId) {
    // Item.create runs each value's save pipeline (html is written to a file and becomes the
    // storage seed publish uploads); createNewItem would store it raw.
    const item = await Item.create({ ...propertyBag, modelName })
    const proc = await manager.createPublish(item, managedAddress, wallet, options)
    return { item, proc, resumed: false, existing: false }
  }

  const item = await Item.find({ seedLocalId: earlierId })
  // Item.find is typed IItem; createPublish needs the Item itself.
  if (!(item instanceof Item)) {
    throw new Error(`The ${modelName} ${earlierId} sent under ${nonceKey} isn't in feed-publish's database.`)
  }

  const running = manager.getPublish(earlierId)
  const status = running?.getSnapshot?.().status
  if (running && status === 'active') {
    return { item, proc: running, resumed: true, existing: true }
  }

  // A part sent and never settled (the process ended mid-send) holds the item until the chain says
  // what became of it. Settle it here; createPublish resolves undefined while it is open.
  if ((await manager.publishBlocker(earlierId)) === 'attempt_open') {
    const settled = await manager.settleAttestationAttempt(earlierId, managedAddress)
    if (settled.status === 'unknown') throw outcomeUnknown(earlierId, settled.reason)
  }

  const proc = await manager.createPublish(item, managedAddress, wallet, options)
  return { item, proc, resumed: true, existing: false }
}
