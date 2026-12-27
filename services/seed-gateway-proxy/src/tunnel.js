/**
 * The Hyper session to the operator, and when to replace it. `openProxy` makes a gateway-hyper
 * `createGatewayProxy`.
 *
 * A timeout can mean that one read is stuck or that the whole session is dead, and we can't tell
 * which. So requests from then on go to a new session, and the old one stays open until those
 * already on it have ended: an upload on another of its streams may be fine.
 */
export function createTunnel(openProxy) {
  const sessions = new Set()

  function open() {
    const session = { proxy: openProxy(), inFlight: 0 }
    sessions.add(session)
    return session
  }

  let current = open()

  function closeIfDone(session) {
    if (session === current || session.inFlight > 0) return
    sessions.delete(session)
    session.proxy.close().catch((err) => {
      console.warn('[seed-gateway-proxy] error while closing the old session:', err)
    })
  }

  function forward(req, answer) {
    const session = current
    session.inFlight += 1
    let left = false
    const leave = () => {
      if (left) return
      left = true
      session.inFlight -= 1
      closeIfDone(session)
    }
    answer.once('answered', leave)
    // The client left or the request timed out; gateway-hyper abandons it on the same event.
    answer.once('close', leave)
    answer.once('timedOut', () => {
      if (session !== current) return
      current = open()
      console.warn(
        `[seed-gateway-proxy] ${req.method} ${req.url} timed out; opened a new session` +
          ` (${session.inFlight - 1} others still on the old one)`,
      )
    })
    session.proxy.handleNode(req, answer)
  }

  return {
    mode: 'hyper-dht',
    forward,
    close: () => Promise.all([...sessions].map(({ proxy }) => proxy.close())),
  }
}
