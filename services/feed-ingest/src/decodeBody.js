import sniffEncoding from 'html-encoding-sniffer'

const HTML_TYPE = /^\s*(text\/html|application\/xhtml\+xml)\s*(;|$)/i

/**
 * A response's bytes as text, by the charset its `Content-Type` names. An HTML page whose
 * response names none is read for a `<meta charset>`, as browsers do. Everything else, and a
 * charset we don't know, is UTF-8. An XML declaration's encoding isn't read.
 *
 * @param {Buffer} buf
 * @param {string | null} contentType
 * @returns {string}
 */
export function decodeBody(buf, contentType) {
  const named = /;\s*charset\s*=\s*"?([^\s;"]+)/i.exec(contentType ?? '')?.[1]
  const charset = HTML_TYPE.test(contentType ?? '')
    ? sniffEncoding(buf, { transportLayerEncodingLabel: named, defaultEncoding: 'UTF-8' })
    : named
  try {
    return new TextDecoder(charset ?? 'utf-8').decode(buf)
  } catch {
    return new TextDecoder('utf-8').decode(buf)
  }
}
