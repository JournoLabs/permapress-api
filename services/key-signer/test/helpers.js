// Test-only stand-ins for what KMS returns: a DER ECDSA signature and an SPKI public key.
import { secp256k1 } from '@noble/curves/secp256k1'
import { bytesToHex, hexToBytes } from 'viem'

export const N = secp256k1.CURVE.n

// SubjectPublicKeyInfo header for an uncompressed secp256k1 point (id-ecPublicKey, secp256k1),
// the form KMS GetPublicKey returns.
const SPKI_HEADER = hexToBytes('0x3056301006072a8648ce3d020106052b8104000a034200')

export function spkiOf(uncompressedPoint) {
  const out = new Uint8Array(SPKI_HEADER.length + uncompressedPoint.length)
  out.set(SPKI_HEADER)
  out.set(uncompressedPoint, SPKI_HEADER.length)
  return out
}

function derInt(n) {
  let hex = n.toString(16)
  if (hex.length % 2) hex = `0${hex}`
  let bytes = hexToBytes(`0x${hex}`)
  if (bytes[0] & 0x80) bytes = Uint8Array.of(0, ...bytes)
  return Uint8Array.of(0x02, bytes.length, ...bytes)
}

export function derOf(r, s) {
  const body = Uint8Array.of(...derInt(r), ...derInt(s))
  return Uint8Array.of(0x30, body.length, ...body)
}

/** Sign a digest as KMS would, returning both DER forms of the same signature. */
export function kmsLikeSign(privateKey, digest) {
  const sig = secp256k1.sign(hexToBytes(digest), hexToBytes(privateKey), { lowS: true })
  return { low: derOf(sig.r, sig.s), high: derOf(sig.r, N - sig.s) }
}

export function publicPoint(privateKey) {
  return secp256k1.getPublicKey(hexToBytes(privateKey), false)
}

export { bytesToHex }
