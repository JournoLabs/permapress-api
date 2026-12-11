#!/usr/bin/env node
/**
 * commit-msg hook: every commit names the PermaPress issue it belongs to (docs/issue-tracking.md).
 *
 * Passes when the message has `Refs #N` (work toward an issue), `Completes #N` (the commit that
 * finishes it) or a `Refs: none` line (internal work). Merge and fixup!/squash!/amend! commits are
 * skipped. Closing keywords (Fixes #N and the like) pass with a warning: GitHub would close the
 * issue when the commit reaches the default branch, but issues close once production runs them
 * (scripts/reconcile-issues.mjs does that).
 *
 * Issues live in JournoLabs/permapress. With `--qualified` (the permapress-api hook) only
 * `JournoLabs/permapress#N` counts, since a bare `#N` there names a permapress-api issue.
 *
 * A clone whose own issues live in another repository names it in `ISSUES_PRIVATE_REPO` or
 * `git config permapress.issuesPrivateRepo` (owner/name). Refs qualified with that repository then
 * count too, and are listed apart (`privateRefs`); reconcile-issues.mjs reads them from there.
 *
 * permapress-api keeps an identical copy at scripts/check-commit-message.mjs; change both.
 * Installed through `.githooks/commit-msg` (`git config core.hooksPath .githooks`). On rejection
 * it lists the open Ready and In progress issues on board 4, best match for the branch first.
 * `git commit --no-verify` skips it once.
 */

import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

export const BOARD = { owner: 'JournoLabs', number: 4, id: 'PVT_kwDOC2xOfc4BUzgv' }
export const REPO = 'JournoLabs/permapress'

/** The repository this clone's own issues live in when it isn't REPO, or null. */
export function privateIssueRepo() {
  if (process.env.ISSUES_PRIVATE_REPO) return process.env.ISSUES_PRIVATE_REPO
  try {
    return execFileSync('git', ['config', '--get', 'permapress.issuesPrivateRepo'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim() || null
  } catch {
    return null
  }
}

const SKIP_SUBJECT = /^(Merge |fixup! |squash! |amend! )/
const REFS_NONE = /^refs:\s*none\s*$/im
const SCISSORS = /^# -+ >8 -+$/m
const KEYWORD = String.raw`\b(refs?|completes|fix(?:es|ed)?|close[sd]?|resolve[sd]?)\b:?\s+`
const ONE_REF = String.raw`(?:[\w.-]+\/)?(?:[\w.-]+)?#\d+\b`
const REF_LIST = new RegExp(`${KEYWORD}(${ONE_REF}(?:\\s*(?:,|and)\\s*${ONE_REF})*)`, 'gi')
const ONE_REF_PARTS = /((?:[\w.-]+\/)?[\w.-]+)?#(\d+)\b/gi
const PUBLIC_QUALIFIER = /^(JournoLabs\/)?permapress$/i

/** The repository part of an owner/name, or the name itself. */
const repoName = (r) => r.toLowerCase().split('/').pop()
const CLOSING = /^(fix|close|resolve)/i

/** Message text as git will store it: no comment lines, nothing below the scissors line. */
function stripComments(message) {
  const cut = message.search(SCISSORS)
  const kept = cut === -1 ? message : message.slice(0, cut)
  return kept
    .split('\n')
    .filter((line) => !line.startsWith('#'))
    .join('\n')
}

/**
 * Issue numbers a message references after a keyword. `completes` holds those named by
 * Completes (or a closing keyword). With `qualified`, bare `#N` refs are listed in `bare` instead.
 * Refs qualified with `privateRepo` go to `privateRefs` (and `privateCompletes`); refs to any other
 * repository are not counted.
 */
export function parseRefs(message, { qualified = false, privateRepo = null } = {}) {
  const refs = new Set()
  const completes = new Set()
  const privateRefs = new Set()
  const privateCompletes = new Set()
  const closing = []
  const bare = []
  for (const m of message.matchAll(REF_LIST)) {
    const keyword = m[1]
    const completing = /^completes$/i.test(keyword) || CLOSING.test(keyword)
    for (const r of m[2].matchAll(ONE_REF_PARTS)) {
      const n = Number(r[2])
      const q = r[1]
      if (q && !PUBLIC_QUALIFIER.test(q)) {
        if (privateRepo && (q.toLowerCase() === privateRepo.toLowerCase() || q.toLowerCase() === repoName(privateRepo))) {
          privateRefs.add(n)
          if (completing) privateCompletes.add(n)
        }
        continue
      }
      if (qualified && !q) {
        bare.push(n)
        continue
      }
      refs.add(n)
      if (completing) completes.add(n)
      if (CLOSING.test(keyword)) closing.push({ keyword, n })
    }
  }
  return {
    refs: [...refs],
    completes: [...completes],
    closing,
    bare,
    privateRefs: [...privateRefs],
    privateCompletes: [...privateCompletes],
  }
}

export function checkCommitMessage(message, { qualified = false, privateRepo = null } = {}) {
  const text = stripComments(message)
  const subject = text.trimStart().split('\n', 1)[0]
  if (SKIP_SUBJECT.test(subject)) return { ok: true, skipped: true, refs: [], warnings: [] }

  const { refs, closing, bare, privateRefs } = parseRefs(text, { qualified, privateRepo })
  const warnings = closing.map(
    ({ keyword, n }) =>
      `"${keyword} #${n}" closes the issue when it reaches the default branch, before production ` +
      `runs it. Use "Completes ${qualified ? REPO : ''}#${n}" on the commit that finishes it.`,
  )
  for (const n of bare) {
    warnings.push(`"#${n}" names a permapress-api issue. Write "${REPO}#${n}" for a PermaPress issue.`)
  }
  const ok = refs.length > 0 || privateRefs.length > 0 || REFS_NONE.test(text)
  return { ok, skipped: false, refs, warnings }
}

const BRANCH_TYPES = new Set(['feat', 'fix', 'chore', 'docs', 'refactor', 'test', 'perf', 'build', 'ci', 'wip'])
const words = (s) =>
  s
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter((w) => w.length >= 3 && !BRANCH_TYPES.has(w))

export function suggestIssues(branch, issues) {
  const branchWords = new Set(words(branch))
  return issues
    .map((issue) => ({ issue, score: words(issue.title).filter((w) => branchWords.has(w)).length }))
    .filter((s) => s.score > 0)
    .sort((a, b) => b.score - a.score || b.issue.number - a.issue.number)
    .map((s) => s.issue)
}

/**
 * Board 4 items for the given repositories' issues (REPO by default):
 * `{ itemId, repo, number, title, status, release }`.
 */
export function fetchBoardItems({ timeout, repos = [REPO] } = {}) {
  const out = execFileSync(
    'gh',
    ['project', 'item-list', String(BOARD.number), '--owner', BOARD.owner, '--limit', '1000', '--format', 'json'],
    { encoding: 'utf8', timeout, stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 64 * 1024 * 1024 },
  )
  return JSON.parse(out)
    .items.filter((i) => i.content?.type === 'Issue' && repos.includes(i.content.repository))
    .map((i) => ({
      itemId: i.id,
      repo: i.content.repository,
      number: i.content.number,
      title: i.content.title,
      status: i.status ?? null,
      release: i.release ?? null,
    }))
}

function currentBranch() {
  try {
    return execFileSync('git', ['branch', '--show-current'], { encoding: 'utf8' }).trim()
  } catch {
    return ''
  }
}

function printOpenWork(prefix) {
  let open
  try {
    open = fetchBoardItems({ timeout: 5000 }).filter((i) => i.status === 'Ready' || i.status === 'In progress')
  } catch {
    return
  }
  if (open.length === 0) return
  const branch = currentBranch()
  const suggested = suggestIssues(branch, open)
  const rest = open.filter((i) => !suggested.includes(i)).sort((a, b) => a.number - b.number)
  console.error('\nOpen issues on board 4:')
  for (const i of suggested) console.error(`  ${prefix}#${i.number}  ${i.title}  (${i.status}; matches branch ${branch})`)
  for (const i of rest) console.error(`  ${prefix}#${i.number}  ${i.title}  (${i.status})`)
}

function main() {
  const qualified = process.argv.includes('--qualified')
  const file = process.argv.slice(2).find((a) => !a.startsWith('--'))
  if (!file) {
    console.error('usage: check-commit-message.mjs [--qualified] <commit-msg-file>')
    process.exit(2)
  }
  const result = checkCommitMessage(readFileSync(file, 'utf8'), { qualified, privateRepo: privateIssueRepo() })
  for (const w of result.warnings) console.error(`commit-msg: warning: ${w}`)
  if (result.ok) return
  const prefix = qualified ? REPO : ''
  console.error(
    `commit-msg: the message names no PermaPress issue. Add "Refs ${prefix}#N" (or "Completes ${prefix}#N"\n` +
      'on the commit that finishes the issue), or a "Refs: none" line for internal work with no issue.\n' +
      'See docs/issue-tracking.md in permapress. Skip once with git commit --no-verify.',
  )
  printOpenWork(prefix)
  process.exit(1)
}

if (process.argv[1] === fileURLToPath(import.meta.url)) main()
