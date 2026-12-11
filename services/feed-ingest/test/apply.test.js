import assert from 'node:assert/strict'
import test from 'node:test'
import { applyMapping, rssItemToSources } from '@seedprotocol/mapping'

const targets = [
  { name: 'title', dataType: 'Text' },
  { name: 'html', dataType: 'Text' },
  { name: 'summary', dataType: 'Text' },
  { name: 'authors', dataType: 'List', refValueType: 'Relation', ref: 'Identity' },
]

test('applyMapping maps RSS item fields onto Post properties', () => {
  const rawItem = {
    title: 'Hello from feed',
    'content:encoded': '<p>Body</p>',
    contentSnippet: 'Body',
    link: 'https://example.com/hello',
    guid: 'https://example.com/hello',
  }
  const sources = rssItemToSources(rawItem)
  const mappings = [
    { sourceId: 'rss-title', propertyName: 'title' },
    { sourceId: 'rss-content:encoded', propertyName: 'html' },
    { sourceId: 'rss-contentSnippet', propertyName: 'summary' },
  ]
  const bag = applyMapping(sources, mappings, targets)
  assert.equal(bag.title, 'Hello from feed')
  assert.equal(bag.html, '<p>Body</p>')
  assert.equal(bag.summary, 'Body')
})

test('applyMapping emits identity refs from lookup entries', () => {
  const rawItem = {
    title: 'Hello from feed',
    author: 'Mira Chen',
    guid: 'https://example.com/hello',
  }
  const sources = rssItemToSources(rawItem)
  const mappings = [
    { sourceId: 'rss-title', propertyName: 'title' },
    {
      sourceId: 'rss-author',
      propertyName: 'authors',
      resolve: 'lookup',
      lookup: { entries: [{ value: 'Mira Chen', ref: 'local_1' }] },
    },
  ]
  const bag = applyMapping(sources, mappings, targets)
  assert.deepEqual(bag.authors, ['local_1'])
})

test('applyMapping omits authors when the sample has no lookup entry', () => {
  const rawItem = {
    title: 'Hello from feed',
    author: 'Sam Ortiz',
    guid: 'https://example.com/hello',
  }
  const sources = rssItemToSources(rawItem)
  const mappings = [
    {
      sourceId: 'rss-author',
      propertyName: 'authors',
      resolve: 'lookup',
      lookup: { entries: [{ value: 'Mira Chen', ref: 'local_1' }] },
    },
  ]
  const bag = applyMapping(sources, mappings, targets)
  assert.equal(bag.authors, undefined)
})
