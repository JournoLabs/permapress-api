import { Writable } from 'node:stream'

/**
 * What the gateway's answer is written to, in place of the client's response. It has the parts of
 * `ServerResponse` that gateway-hyper and `localUpstream.js` use, and passes them on as they come,
 * except that:
 *
 * - with `answerMiss`, a 404 is held, and `answerMiss({ status, headers, chunks })` answers instead;
 * - once `timeOut` has answered, whatever the gateway sends is dropped. A second `writeHead` on
 *   the client's response would throw, and uncaught that stops the process.
 *
 * It emits `answered` when the gateway ends its answer. When the client leaves first, or `timeOut`
 * answers, it emits `close` without `writableEnded`, which is how gateway-hyper learns to abandon
 * the request. `timeOut` emits `timedOut` before that.
 */
export class UpstreamAnswer extends Writable {
  statusCode = 200
  headersSent = false
  #req
  #res
  #answerMiss
  #miss = null

  constructor(req, res, answerMiss) {
    super()
    this.#req = req
    this.#res = res
    this.#answerMiss = answerMiss
    // Writes that arrive after the end, or after the client left, have nowhere to go.
    this.on('error', () => {})
    res.once('close', () => this.destroy())
  }

  writeHead(status, headers) {
    if (this.headersSent) {
      console.warn(
        `[seed-gateway-proxy] late response ignored: ${this.#req.method} ${this.#req.url}`,
      )
      return this
    }
    if (status === 404 && this.#answerMiss) this.#miss = { status, headers, chunks: [] }
    else this.#res.writeHead(status, headers)
    this.statusCode = status
    this.headersSent = true
    return this
  }

  end(...args) {
    this.emit('answered')
    return super.end(...args)
  }

  /** Answers 502 in the gateway's place. */
  timeOut(message) {
    this.headersSent = true
    this.#res.writeHead(502, { 'Content-Type': 'text/plain; charset=utf-8' })
    this.#res.end(message)
    this.emit('timedOut')
    this.destroy()
  }

  _write(chunk, encoding, done) {
    if (this.#miss) {
      this.#miss.chunks.push(chunk)
      done()
    } else {
      this.#res.write(chunk, encoding, done)
    }
  }

  _final(done) {
    if (this.#miss) {
      this.#answerMiss(this.#miss)
      done()
    } else {
      this.#res.end(done)
    }
  }
}
