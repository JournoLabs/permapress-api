import assert from 'node:assert/strict'
import { test } from 'node:test'
import { publicRoute } from '../src/routes.js'

const ID = 'aB3_-'.padEnd(43, 'x')

for (const [method, path, route] of [
  ['POST', '/api/upload/arweave/batch', 'upload'],
  ['GET', `/api/upload/arweave/data/${ID}`, 'read'],
  ['HEAD', `/api/upload/arweave/status/${ID}`, 'read'],
  ['GET', `/raw/${ID}`, 'read'],
  ['GET', `/raw/${ID}/images/a%20b.png`, 'read'],
  ['GET', `/${ID}`, 'read'],
  ['GET', `/${ID}/index.html`, 'read'],
  ['GET', '/info', 'read'],
  ['GET', '/price/1000000', 'read'],
  ['POST', '/graphql', 'read'],

  ['GET', '/api/upload/arweave/batch', null],
  ['PUT', '/api/upload/arweave/batch', null],
  ['POST', '//api/upload/arweave/batch', null],
  ['POST', '/api/upload/arweave/batch/', null],
  ['POST', '/api%2Fupload/arweave/batch', null],
  ['POST', '/raw/../api/upload/arweave/batch', null],
  ['POST', `/raw/${ID}`, null],
  ['DELETE', `/raw/${ID}`, null],
  ['GET', `/raw/${ID}/../../admin`, null],
  ['GET', `/raw/${ID}/%2e%2E/admin`, null],
  ['GET', `/raw/${ID}/..\\admin`, null],
  ['GET', `/raw/${ID}x`, null],
  ['GET', '/raw/short', null],
  ['POST', '/api/upload/tx', null],
  ['GET', '/price/many', null],
  ['POST', '/tx', null],
  ['GET', '/', null],
  ['GET', '', null],
]) {
  test(`${method} ${path || '(the mount itself)'} is ${route ?? 'refused'}`, () => {
    assert.equal(publicRoute(method, path), route)
  })
}
