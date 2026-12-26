/**
 * HTTP helpers every sidecar holds a copy of, because each image builds from its own folder.
 * The copies must stay byte-identical: `scripts/check-http-util` fails when they differ (pre-commit
 * and `scripts/test-sidecars` run it). Edit one, then copy it over the others with
 * `scripts/check-http-util --fix <service>`. feed-ingest's tests cover it.
 */

const MIB = 1024 * 1024

/** The trimmed value, or undefined when it's missing or blank. */
export function trimEnv(value) {
  const trimmed = value?.trim()
  return trimmed || undefined
}

/**
 * A request's JSON body, `{}` when it's empty.
 *
 * Past `maxBytes` it rejects with `statusCode` 413, keeping none of the body: at once when
 * Content-Length already says so, otherwise at the chunk that passes the limit. The rest is read
 * and dropped, so a client that sends its whole request before reading still gets the answer.
 * A body that isn't JSON rejects with the SyntaxError.
 */
export function readJsonBody(req, maxBytes) {
  return new Promise((resolve, reject) => {
    let chunks = []
    let total = 0
    let refused = false
    const refuse = () => {
      refused = true
      chunks = []
      const err = new Error(`The request is larger than ${maxBytes / MIB} MiB`)
      err.statusCode = 413
      reject(err)
    }
    req.on('data', (chunk) => {
      if (refused) return
      total += chunk.byteLength
      if (total > maxBytes) refuse()
      else chunks.push(chunk)
    })
    req.on('end', () => {
      if (refused) return
      try {
        const raw = Buffer.concat(chunks, total).toString('utf8')
        resolve(raw ? JSON.parse(raw) : {})
      } catch (err) {
        reject(err)
      }
    })
    req.on('error', reject)
    if (Number(req.headers['content-length']) > maxBytes) refuse()
  })
}
