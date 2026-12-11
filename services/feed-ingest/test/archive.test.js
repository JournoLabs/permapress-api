import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { assembleArchive } from '../src/archive.generated.js'

// Written by permapress/scripts/gen-derive-assemble-parity.ts from the SPA's own output.
const fixture = JSON.parse(
  readFileSync(
    new URL(
      '../../../permapress_api/auto_publish/tests/fixtures/derive_assemble_parity.json',
      import.meta.url,
    ),
    'utf8',
  ),
)

test('/archive writes the bytes the SPA writes for the same input (0177)', () => {
  assert.ok(fixture.archiveCases.length > 100)
  for (const { head, body, html } of fixture.archiveCases) {
    assert.equal(assembleArchive(head, body), html, JSON.stringify(body))
  }
})

test('the parity cases assemble to the html the SPA seals', () => {
  for (const c of fixture.cases) {
    if (!c.expected.archiveInput) continue
    const { head, body } = c.expected.archiveInput
    assert.equal(assembleArchive(head, body), c.expected.html, c.name)
  }
})
