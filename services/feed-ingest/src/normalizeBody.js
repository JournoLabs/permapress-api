import { JSDOM } from 'jsdom'

/**
 * Port of packages/app feedBodyDedup — strip leading title/dek/hero twins (0093 render-time).
 * Extract no longer calls this (0119); kept for unit coverage of the algorithm.
 */

function normalizeUrlForComparison(url, baseUrl) {
  try {
    const resolved = baseUrl ? new URL(url, baseUrl).href : new URL(url).href
    const u = new URL(resolved)
    u.hash = ''
    return u.href
  } catch {
    return url.trim()
  }
}

function lastUrlPathSegment(pathname) {
  const parts = pathname.split('/').filter(Boolean)
  return parts[parts.length - 1] ?? ''
}

function feedHeroImageUrlsMatch(src, featured, baseUrl) {
  const normalizedSrc = normalizeUrlForComparison(src, baseUrl)
  const normalizedFeatured = normalizeUrlForComparison(featured, baseUrl)
  if (normalizedSrc === normalizedFeatured) return true
  try {
    const ua = new URL(normalizedSrc)
    const ub = new URL(normalizedFeatured)
    let sa = decodeURIComponent(lastUrlPathSegment(ua.pathname))
    let sb = decodeURIComponent(lastUrlPathSegment(ub.pathname))
    const minLen = 20
    if (sa.length >= minLen && sb.length >= minLen) {
      if (sa === sb) return true
      if (sa.includes(sb) || sb.includes(sa)) return true
    }
    if (sb.length >= minLen && normalizedSrc.includes(sb)) return true
    const q = (u) =>
      u.searchParams.get('id') ??
      u.searchParams.get('txId') ??
      u.searchParams.get('tx')
    const qa = q(ua)
    const qb = q(ub)
    if (qa && qb && qa.length >= minLen && qa === qb) return true
  } catch {
    /* noop */
  }
  return false
}

function imgCandidateSrcs(img) {
  const out = []
  const push = (s) => {
    const t = s?.trim()
    if (t) out.push(t)
  }
  push(img.getAttribute('src'))
  const srcset = img.getAttribute('srcset')
  if (srcset) {
    for (const part of srcset.split(',')) {
      push(part.trim().split(/\s/)[0])
    }
  }
  push(img.getAttribute('data-src'))
  push(img.getAttribute('data-original'))
  return out
}

function normalizeTextForDedup(s) {
  return s
    .trim()
    .replace(/''/g, "'")
    .replace(/[\u2018\u2019\u201A]/g, "'")
}

function textMatches(element, target) {
  const elText = normalizeTextForDedup(element.textContent ?? '')
  const want = normalizeTextForDedup(target)
  if (!want) return false
  return elText === want || elText.startsWith(want) || want.startsWith(elText)
}

function imgMatchesFeatured(img, featuredUrl, baseUrl) {
  for (const cand of imgCandidateSrcs(img)) {
    if (feedHeroImageUrlsMatch(cand, featuredUrl, baseUrl)) return true
  }
  return false
}

function firstImgInElement(el) {
  if (el.tagName === 'IMG') return el
  return el.querySelector('img')
}

function isWhitespaceText(node, Node) {
  return node.nodeType === Node.TEXT_NODE && (node.textContent ?? '').trim() === ''
}

function isDuplicateFeaturedNode(el, featuredUrl, baseUrl) {
  if (el.tagName === 'FIGURE' || el.tagName === 'PICTURE') {
    const img = firstImgInElement(el)
    return img != null && imgMatchesFeatured(img, featuredUrl, baseUrl)
  }
  if (el.tagName === 'IMG') {
    return imgMatchesFeatured(el, featuredUrl, baseUrl)
  }
  return false
}

function isDuplicateTitleNode(el, title) {
  const tag = el.tagName
  if (
    tag.length === 2 &&
    tag.startsWith('H') &&
    tag.charCodeAt(1) >= 0x31 &&
    tag.charCodeAt(1) <= 0x36
  ) {
    return textMatches(el, title)
  }
  return false
}

function isDuplicateSummaryNode(el, summary) {
  if (el.tagName === 'P') return textMatches(el, summary)
  return false
}

export function stripLeadingDuplicateHeroFromFeedHtml(html, options) {
  const { featureImage, title, summary, baseUrl } = options
  if (!featureImage && !title && !summary) return html

  const trimmed = html.trim()
  if (!trimmed) return html

  const wrapped =
    trimmed.toLowerCase().startsWith('<!doctype') ||
    trimmed.toLowerCase().startsWith('<html')
      ? trimmed
      : `<!DOCTYPE html><html><body>${trimmed}</body></html>`
  const dom = new JSDOM(wrapped)
  const { Node } = dom.window
  const body = dom.window.document.body
  if (!body) return html
  if (!body.innerHTML.trim()) return html

  while (body.firstChild) {
    const node = body.firstChild
    if (isWhitespaceText(node, Node)) {
      body.removeChild(node)
      continue
    }
    if (node.nodeType !== Node.ELEMENT_NODE) break

    const el = node
    let remove = false
    if (featureImage && isDuplicateFeaturedNode(el, featureImage, baseUrl)) {
      remove = true
    } else if (title && isDuplicateTitleNode(el, title)) {
      remove = true
    } else if (summary && isDuplicateSummaryNode(el, summary)) {
      remove = true
    }

    if (!remove) break
    body.removeChild(node)
  }

  const after = body.innerHTML.trim()
  if (after === '') return html
  return after
}

/**
 * @param {{ processedHtml: string, metadata: { title?: string, summary?: string, featuredImageUrl?: string }, baseUrl?: string }} input
 */
export function normalizeBody(input) {
  const { processedHtml, metadata, baseUrl } = input
  const title = metadata?.title?.trim()
  const summary = metadata?.summary?.trim()
  const featuredUrl = metadata?.featuredImageUrl?.trim()

  if (!title && !summary && !featuredUrl) {
    return processedHtml
  }

  return stripLeadingDuplicateHeroFromFeedHtml(processedHtml, {
    title,
    summary,
    featureImage: featuredUrl,
    baseUrl,
  })
}
