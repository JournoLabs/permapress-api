import { request } from 'node:http'

/**
 * Asks Django whether an upload may go, and tells it how the upload ended
 * (permapress_api/uploads/views.py).
 *
 * `host` is Django's public host name: production refuses any other, and redirects what doesn't say
 * it came over HTTPS. `fetch` can't set Host, so this uses `node:http`.
 */
export function createMeter({ url, secret, host, timeoutMs = 5000 }) {
  function post(path, body) {
    return new Promise((resolve, reject) => {
      const payload = JSON.stringify(body)
      const req = request(
        `${url}${path}`,
        {
          method: 'POST',
          signal: AbortSignal.timeout(timeoutMs),
          headers: {
            Host: host,
            'X-Forwarded-Proto': 'https',
            'X-Upload-Meter-Secret': secret,
            'Content-Type': 'application/json',
            'Content-Length': Buffer.byteLength(payload),
          },
        },
        (res) => {
          let text = ''
          res.setEncoding('utf8')
          res.on('data', (chunk) => {
            text += chunk
          })
          res.on('error', reject)
          res.on('end', () => {
            if (res.statusCode >= 200 && res.statusCode < 300) resolve(text)
            else reject(new Error(`the upload meter answered ${res.statusCode}`))
          })
        },
      )
      req.on('error', reject)
      req.end(payload)
    })
  }

  return {
    /** `{ allow: true, chargeId }` or `{ allow: false, status }`; throws when Django can't say. */
    async reserve({ pass, bytes, ip }) {
      const answer = JSON.parse(await post('/reserve', { pass, bytes, ip }))
      if (answer.allow === true) return { allow: true, chargeId: answer.chargeId ?? null }
      if (answer.allow === false && Number.isInteger(answer.status)) {
        return { allow: false, status: answer.status }
      }
      throw new Error('the upload meter gave no answer')
    },

    /** Not retried: a charge nobody settles stands. */
    async settle(chargeId, stored) {
      try {
        await post(`/${chargeId}/settle`, { stored })
      } catch (err) {
        console.warn(`[seed-gateway-proxy] charge ${chargeId} was not settled: ${err.message}`)
      }
    },
  }
}
