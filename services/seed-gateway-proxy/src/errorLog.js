const BODY_LOG_CHARS = 200

/**
 * Log each error answer (status 400 and up) with its time and the start of its body, which holds
 * the tunnel's or the operator's reason. A 404 is left out: the operator answers one for every item
 * it no longer holds.
 *
 * Install after the timeout's `res.end` wrapper. The timeout logs its own line and ends the
 * response underneath this, so an answer that comes later finds it ended and isn't logged.
 */
export function logErrorAnswers(req, res) {
  const started = Date.now()
  const write = res.write.bind(res)
  const end = res.end.bind(res)
  let body = ''

  const keep = (chunk) => {
    if (res.statusCode < 400 || body.length >= BODY_LOG_CHARS) return
    if (chunk == null || typeof chunk === 'function') return
    body += Buffer.from(chunk).subarray(0, BODY_LOG_CHARS).toString('utf8')
  }

  res.write = (chunk, ...rest) => {
    keep(chunk)
    return write(chunk, ...rest)
  }
  res.end = (...args) => {
    if (!res.writableEnded && res.statusCode >= 400 && res.statusCode !== 404) {
      keep(args[0])
      const reason = body.slice(0, BODY_LOG_CHARS).replace(/\s+/g, ' ').trim()
      console.warn(
        `[seed-gateway-proxy] ${req.method} ${req.url}: ${res.statusCode} in ${Date.now() - started} ms` +
          (reason ? `: ${reason}` : ''),
      )
    }
    return end(...args)
  }
}
