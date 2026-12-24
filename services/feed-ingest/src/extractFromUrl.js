import { fetchPage } from './fetchPage.js'
import { JSDOM } from 'jsdom'
import { extractPageImages, processHtml } from './extractArticle.js'
import { materializeImages } from './materializeImages.js'
import { ARCHIVE_UA } from './fetchText.js'
import { assertSafeHttpUrl } from './ssrf.js'

function withMetadata(out, metadata) {
  if (metadata?.title) out.title = metadata.title
  if (metadata?.summary) out.summary = metadata.summary
  if (metadata?.featuredImageUrl) out.featureImageUrl = metadata.featuredImageUrl
  if (metadata?.siteName) out.siteName = metadata.siteName
  if (metadata?.datePublished) out.datePublished = metadata.datePublished
  if (metadata?.ogType) out.ogType = metadata.ogType
  if (metadata?.jsonLdTypes?.length) out.jsonLdTypes = metadata.jsonLdTypes
  if (metadata?.icons?.length) out.icons = metadata.icons
  if (metadata?.manifestUrl) out.manifestUrl = metadata.manifestUrl
  return out
}

/**
 * Full extract pipeline for a canonical article URL.
 * Leaves leading title/dek/hero in `html` (0119); public pages strip when typesetting.
 *
 * With `allowEmpty`, a page whose body can't be extracted returns `html: ''` and the page's own
 * metadata instead of a 422 (portfolio resolve: a player page, or a paywall's teaser shell).
 * With `archive`, the page and its images are read as Re-publish reads them, under
 * `ARCHIVE_UA`, which the site's robots.txt names. Django checks robots.txt for the page's
 * address only; image addresses aren't checked.
 *
 * @param {string} url
 * @param {{ allowEmpty?: boolean, archive?: boolean }} [opts]
 * @returns {Promise<{ html: string, finalUrl: string, title?: string, summary?: string, featureImageUrl?: string, siteName?: string, datePublished?: string, ogType?: string, jsonLdTypes?: string[], icons?: Array<{ url: string, sizes?: string }>, manifestUrl?: string }>}
 */
export async function extractFromUrl(url, opts = {}) {
  assertSafeHttpUrl(url)
  const agent = opts.archive ? { userAgent: ARCHIVE_UA } : {}
  const { html: rawHtml, finalUrl } = await fetchPage(url, agent)
  let processed
  try {
    processed = processHtml(rawHtml, finalUrl)
  } catch (err) {
    if (opts.allowEmpty && err?.statusCode === 422) {
      return withMetadata({ html: '', finalUrl }, err.metadata)
    }
    throw err
  }
  const html = await materializeImages(processed.processedHtml, finalUrl, agent)
  return withMetadata({ html, finalUrl }, processed.metadata)
}

/**
 * The images a page names, for the clip image picker (permapress 0266). Fetched like an extract,
 * without Readability.
 *
 * @param {string} url
 * @returns {Promise<{ finalUrl: string, images: Array<{ url: string, source: string, width?: number, height?: number, sizes?: string }>, manifestUrl?: string }>}
 */
export async function pageImagesFromUrl(url) {
  assertSafeHttpUrl(url)
  const { html, finalUrl } = await fetchPage(url)
  const { document } = new JSDOM(html, { url: finalUrl }).window
  return { finalUrl, ...extractPageImages(document, finalUrl) }
}
