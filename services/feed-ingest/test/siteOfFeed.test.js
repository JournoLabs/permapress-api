import assert from 'node:assert/strict'
import { test } from 'node:test'
import { siteOfFeed } from '../src/index.js'

const rss = (channel, items = '') =>
  `<?xml version="1.0"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>T</title>${channel}${items}</channel></rss>`
const item = (inner) => `<item><title>Post</title><guid>${inner.length}</guid>${inner}</item>`
const atom = (head, entries = '') =>
  `<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>T</title>${head}${entries}</feed>`

test('an RSS channel gives its link, not its atom:link', async () => {
  const xml = rss('<atom:link href="https://a.test/feed/" rel="self"/><link>https://a.test/blog</link>')
  assert.equal((await siteOfFeed(xml)).link, 'https://a.test/blog')
})

test('an Atom feed gives its alternate link, or one with no rel, and never self', async () => {
  const self = '<link rel="self" href="https://a.test/atom.xml"/>'
  assert.equal((await siteOfFeed(atom(`${self}<link rel="alternate" href="https://a.test/"/>`))).link, 'https://a.test/')
  assert.equal((await siteOfFeed(atom(`${self}<link href="https://a.test/b"/>`))).link, 'https://a.test/b')
  assert.equal((await siteOfFeed(atom(self))).link, null)
})

test('a feed with no link or an empty one gives null', async () => {
  assert.equal((await siteOfFeed(rss(''))).link, null)
  assert.equal((await siteOfFeed(rss('<link></link>'))).link, null)
})

test('every dc:creator is a name, and each name is listed once', async () => {
  const xml = rss(
    '<link>https://a.test</link>',
    item('<dc:creator>Ana</dc:creator><dc:creator><![CDATA[Bob]]></dc:creator>') +
      item('<dc:creator>Ana</dc:creator><author>ana@a.test (Ana)</author>'),
  )
  assert.deepEqual((await siteOfFeed(xml)).authors, ['Ana', 'Bob'])
})

test('author names come from RSS author and Atom author when there is no dc:creator', async () => {
  assert.deepEqual((await siteOfFeed(rss('', item('<author>Ana</author>')))).authors, ['Ana'])
  const entry =
    '<entry><id>1</id><title>P</title><author><name>Ana</name></author><author><name>Bob</name></author></entry>'
  assert.deepEqual((await siteOfFeed(atom('', entry))).authors, ['Ana', 'Bob'])
})

test('items that credit nobody give no names', async () => {
  assert.deepEqual((await siteOfFeed(rss('', item('')))).authors, [])
})

test('credits lists the names of each item, and none for an item that names nobody', async () => {
  const items =
    item('<dc:creator>Ana</dc:creator><dc:creator>Bob</dc:creator>') + item('<author>Ana</author>') + item('')
  assert.deepEqual((await siteOfFeed(rss('', items))).credits, [['Ana', 'Bob'], ['Ana'], []])
})
