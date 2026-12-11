/**
 * Flatten enclosure / media:* into string URL fields so rssItemToSources
 * and resolve probes see them as ordinary http(s) values.
 *
 * @param {Record<string, unknown>} item
 * @returns {Record<string, unknown>}
 */
export function flattenRssItemMedia(item) {
  if (!item || typeof item !== 'object') return item
  const out = { ...item }

  const enclosure = item.enclosure
  if (enclosure && typeof enclosure === 'object' && !Array.isArray(enclosure)) {
    const url = enclosure.url ?? enclosure.href
    if (typeof url === 'string' && url.trim()) {
      out.enclosure = url.trim()
      if (typeof enclosure.type === 'string' && enclosure.type.trim()) {
        out['enclosure@type'] = enclosure.type.trim()
      }
    }
  }

  flattenMediaField(out, 'media:content')
  flattenMediaField(out, 'media:thumbnail')

  return out
}

/**
 * @param {Record<string, unknown>} out
 * @param {string} key
 */
function flattenMediaField(out, key) {
  const raw = out[key]
  if (raw == null) return

  const first = Array.isArray(raw) ? raw[0] : raw
  if (typeof first === 'string' && first.trim()) {
    out[key] = first.trim()
    return
  }
  if (first && typeof first === 'object') {
    const attrs = first.$ && typeof first.$ === 'object' ? first.$ : null
    const url = first.url ?? first.href ?? attrs?.url ?? attrs?.href
    if (typeof url === 'string' && url.trim()) {
      out[key] = url.trim()
      const type = first.type ?? attrs?.type
      if (typeof type === 'string' && type.trim()) {
        out[`${key}@type`] = type.trim()
      }
      return
    }
  }
}
