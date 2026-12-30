import { createHash, timingSafeEqual } from 'node:crypto'

const digest = (value) => createHash('sha256').update(value).digest()

/** Whether a request carries `Authorization: Bearer <secret>`. Without a secret, none does. */
export function createReaderCheck(secret) {
  if (!secret) return () => false
  const expected = digest(`Bearer ${secret}`)
  return (req) => timingSafeEqual(digest(req.headers.authorization ?? ''), expected)
}
