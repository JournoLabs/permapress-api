import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { test } from 'node:test'
import { resolveSeedGatewayEndpoints } from '@seedprotocol/sdk'

import { seedGatewayConfig } from '../src/gateway.js'

test('a gateway that answers with an error does not stop the endpoints resolving', async (t) => {
  let requests = 0
  const server = createServer((_req, res) => {
    requests += 1
    res.writeHead(502)
    res.end('Gateway Hyper tunnel error')
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  t.after(() => server.close())
  const base = `http://127.0.0.1:${server.address().port}/api/seed-gateway`

  const endpoints = await resolveSeedGatewayEndpoints(seedGatewayConfig(base))

  assert.ok(endpoints.uploadApiBaseUrl.startsWith(base), endpoints.uploadApiBaseUrl)
  assert.equal(endpoints.arweaveGraphqlUrl, `${base}/graphql`)
  assert.equal(requests, 0)
})
