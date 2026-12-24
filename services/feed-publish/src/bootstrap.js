/**
 * Runs `start` once for every caller: calls made while it runs share the one run, and calls after
 * it finished get its result. A failed run is forgotten, so the next call starts again. Kept out of
 * index.js, which starts the server on import, so tests can drive it.
 */
export function bootstrapOnce(start) {
  let running = null
  return () => {
    running ??= start().catch((err) => {
      running = null
      throw err
    })
    return running
  }
}
