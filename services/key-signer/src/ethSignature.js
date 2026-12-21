// Turning what KMS gives back into what Ethereum expects.
//
// KMS signs a 32-byte digest with ECDSA over secp256k1 and returns the signature DER-encoded,
// with either half of `s`. Ethereum wants `r‖s‖v`, 65 bytes, with low `s` (the EntryPoint and
// most verifiers refuse high `s`) and the recovery id as `v` = 27 or 28. KMS gives no recovery id,
// so both are tried against the key's address.
import {
  bytesToHex,
  concat,
  keccak256,
  numberToHex,
  recoverAddress,
  toBytes,
} from 'viem'
import { publicKeyToAddress } from 'viem/accounts'

const SECP256K1_N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n
const HALF_N = SECP256K1_N / 2n

export class SignatureMismatch extends Error {
  constructor(address) {
    super(`The signature recovers to neither v for ${address}`)
    this.name = 'SignatureMismatch'
  }
}

/** keccak256 of Ethereum's personal_sign prefix and the raw bytes: what `signMessage({ message: { raw } })` signs. */
export function personalDigest(message) {
  const prefix = toBytes(`\x19Ethereum Signed Message:\n${message.length}`)
  return keccak256(concat([prefix, message]))
}

function readDerInteger(der, offset) {
  if (der[offset] !== 0x02) throw new Error('DER signature: expected an INTEGER')
  const length = der[offset + 1]
  let bytes = der.subarray(offset + 2, offset + 2 + length)
  while (bytes.length > 1 && bytes[0] === 0) bytes = bytes.subarray(1)
  return { value: BigInt(bytesToHex(bytes)), next: offset + 2 + length }
}

/** `(r, s)` from a DER ECDSA-Sig-Value: SEQUENCE { INTEGER r, INTEGER s }. */
export function parseDerSignature(der) {
  if (der[0] !== 0x30) throw new Error('DER signature: expected a SEQUENCE')
  // A secp256k1 signature is at most 72 bytes, so the length always fits one byte.
  if (der[1] & 0x80) throw new Error('DER signature: unexpected long-form length')
  const r = readDerInteger(der, 2)
  const s = readDerInteger(der, r.next)
  return { r: r.value, s: s.value }
}

/** The 65-byte personal_sign signature for `digest` from KMS's DER signature, checked against `address`. */
export async function derToEthSignature(der, digest, address) {
  const { r, s: rawS } = parseDerSignature(der)
  const s = rawS > HALF_N ? SECP256K1_N - rawS : rawS
  const rs = concat([numberToHex(r, { size: 32 }), numberToHex(s, { size: 32 })])
  for (const v of [27, 28]) {
    const signature = concat([rs, numberToHex(v, { size: 1 })])
    const recovered = await recoverAddress({ hash: digest, signature })
    if (recovered.toLowerCase() === address.toLowerCase()) return signature
  }
  throw new SignatureMismatch(address)
}

/** The Ethereum address of a KMS public key (DER SubjectPublicKeyInfo ending in the 65-byte point). */
export function spkiToAddress(spki) {
  const point = spki.subarray(spki.length - 65)
  if (point[0] !== 0x04) throw new Error('Public key: expected an uncompressed point')
  return publicKeyToAddress(bytesToHex(point))
}
