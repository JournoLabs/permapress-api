import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { fileURLToPath } from 'node:url'

export const MOUNT = '/api/seed-gateway'

/** A local HTTP server on a free port: `{ url, close }`. */
export async function serve(handler) {
  const server = createServer(handler).listen(0, '127.0.0.1')
  await once(server, 'listening')
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    close() {
      server.closeAllConnections()
      server.close()
    },
  }
}

export async function freePort() {
  const server = createServer().listen(0, '127.0.0.1')
  await once(server, 'listening')
  const { port } = server.address()
  server.close()
  await once(server, 'close')
  return port
}

/** Runs `src/index.js` as the container does, with only `env` set. */
export async function startProxy(env) {
  const port = await freePort()
  const child = spawn(
    process.execPath,
    [fileURLToPath(new URL('../src/index.js', import.meta.url))],
    {
      env: {
        PATH: process.env.PATH,
        SEED_GATEWAY_PROXY_HOST: '127.0.0.1',
        SEED_GATEWAY_PROXY_PORT: String(port),
        SEED_GATEWAY_PUBLIC_RAW_BASE: 'off',
        ...env,
      },
    },
  )
  const proxy = {
    origin: `http://127.0.0.1:${port}`,
    base: `http://127.0.0.1:${port}${MOUNT}`,
    log: '',
    linesFor: (path) => proxy.log.split('\n').filter((line) => line.includes(`${MOUNT}${path}`)),
    async until(check) {
      const deadline = Date.now() + 5000
      while (!check()) {
        assert.ok(Date.now() < deadline, `timed out; the proxy logged:\n${proxy.log}`)
        await new Promise((resolve) => setTimeout(resolve, 10))
      }
    },
    stop: () => child.kill(),
  }
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => {
      proxy.log += chunk
    })
  }
  await proxy.until(() => proxy.log.includes('listening at'))
  return proxy
}
