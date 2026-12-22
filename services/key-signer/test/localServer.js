// Test-only: the signer's handler over plain HTTP with a fake KMS and an in-memory store, for
// checking feed-publish and Django against it on the local twin. Never deploy this.
//
//   PORT=1990 node services/key-signer/test/localServer.js
//
// The function URL's SigV4 check isn't here: every request is taken as coming from a caller
// allowed every route. Keys live in memory and are lost when it stops.
import { createServer } from 'node:http'
import { makeHandler } from '../src/handler.js'
import { fakeKms, memoryStore } from './fakes.js'

const LOCAL_CALLER = 'arn:aws:iam::000000000000:user/local'
const handler = makeHandler({
  kms: fakeKms(),
  store: memoryStore(),
  env: { CREATE_CALLER_ARNS: LOCAL_CALLER, SIGN_CALLER_ARNS: LOCAL_CALLER, SIGN_LIMIT_PER_HOUR: process.env.SIGN_LIMIT_PER_HOUR },
})

const port = Number(process.env.PORT || 1990)
const host = process.env.HOST || '127.0.0.1'

createServer((req, res) => {
  const chunks = []
  req.on('data', (c) => chunks.push(c))
  req.on('end', async () => {
    const out = await handler({
      rawPath: req.url.split('?', 1)[0],
      body: Buffer.concat(chunks).toString('utf8'),
      isBase64Encoded: false,
      requestContext: { http: { method: req.method }, authorizer: { iam: { userArn: LOCAL_CALLER } } },
    })
    console.log(`${req.method} ${req.url} → ${out.statusCode}`)
    res.writeHead(out.statusCode, out.headers)
    res.end(out.body)
  })
}).listen(port, host, () => console.log(`key-signer stand-in on http://${host}:${port}`))
