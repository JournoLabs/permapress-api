/**
 * The control page at `/`: one row per feed, one button per preset. Dev only.
 */
import { escapeXml as esc, feedUrl } from './render.js'
import { joinNames } from './render.js'
import { AUTHOR_LIMIT, authorsOf, PRESETS } from './store.js'

function authorsForm(feed) {
  const a = feed.authorship
  const name = esc(feed.name)
  const selected = (on) => (on ? ' selected' : '')
  const summary = a
    ? `${a.count} mock author${a.count === 1 ? '' : 's'}, ${a.perItem === 'one' ? 'one per item' : `2 to ${a.maxPerItem} per item`}${a.byline === 'joined' ? ', joined in one element' : ''}.`
    : 'One Fixture Author per item.'
  return `<form class="authors" data-authors="${name}">
    Authors: ${summary}<br>
    <label>Pool <input name="count" type="number" min="0" max="${AUTHOR_LIMIT}" value="${a?.count ?? 5}" size="3"></label>
    <label><select name="perItem">
      <option value="one"${selected(a?.perItem !== 'many')}>one author per item</option>
      <option value="many"${selected(a?.perItem === 'many')}>several authors per item</option>
    </select></label>
    <label>up to <input name="maxPerItem" type="number" min="2" value="${a?.maxPerItem ?? 3}" size="3"></label>
    <label>byline <select name="byline">
      <option value="repeat"${selected(a?.byline !== 'joined')}>one element per author</option>
      <option value="joined"${selected(a?.byline === 'joined')}>names joined in one element</option>
    </select></label>
    <button type="submit">Deal authors</button>
    ${a ? `<button type="button" data-authors-clear="${name}">Back to Fixture Author</button>` : ''}
  </form>`
}

function feedSection(feed, baseUrl) {
  const url = feedUrl(baseUrl, feed.name)
  const rows = feed.items
    .map(
      (item) => `<tr>
  <td>${item.id}</td>
  <td>${esc(item.title)}${item.editedAt ? ' <span class="meta">· edited</span>' : ''}</td>
  <td>${esc(joinNames(authorsOf(item))) || '—'}</td>
  <td>${esc(item.preset)}</td>
  <td>${esc(item.category ?? '—')}</td>
  <td><button data-edit="${esc(feed.name)}:${item.id}">Edit in place</button></td>
</tr>`,
    )
    .join('\n')
  const presets = PRESETS.map(
    (p) => `<button data-add="${esc(feed.name)}" data-preset="${p}">${p}</button>`,
  ).join(' ')
  const fail = feed.fail ? `Failing: <code>${esc(JSON.stringify(feed.fail))}</code>` : 'Serving normally.'
  return `<section>
  <h2>${esc(feed.name)}</h2>
  <p>Feed URL for the app: <code>${esc(url)}</code> · <a href="/feeds/${esc(feed.name)}.xml">RSS</a> · <a href="/feeds/${esc(feed.name)}.xml?format=atom">Atom</a></p>
  <p>Add an item: ${presets}
    <label>category <input data-category="${esc(feed.name)}" placeholder="news" size="10"></label></p>
  <p>${fail}
    <button data-fail="${esc(feed.name)}" data-body='{"status":500}'>500</button>
    <button data-fail="${esc(feed.name)}" data-body='{"timeoutMs":40000}'>Timeout</button>
    <button data-fail="${esc(feed.name)}" data-body='{"body":"not a feed"}'>Not XML</button>
    <button data-fail="${esc(feed.name)}" data-body='{}'>Serve normally</button>
    <button data-reset="${esc(feed.name)}">Reset to three new items</button></p>
  ${authorsForm(feed)}
  <table>
    <thead><tr><th>#</th><th>Title</th><th>Authors</th><th>Preset</th><th>Category</th><th></th></tr></thead>
    <tbody>${rows}</tbody>
  </table>
</section>`
}

export function renderControlPage(feeds, baseUrl) {
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Feed fixture</title>
<style>
  :root { --ink: #1a1a1a; --ink-3: #6b6b6b; --paper: #fbfaf7; --rule: #e4e1da; }
  @media (prefers-color-scheme: dark) { :root { --ink: #ecebe7; --ink-3: #9a988f; --paper: #161614; --rule: #33322e; } }
  body { background: var(--paper); color: var(--ink); font: 15px/1.5 ui-sans-serif, system-ui, sans-serif; margin: 0 auto; max-width: 56rem; padding: 24px 16px; }
  a { color: inherit; }
  code { font: 13px ui-monospace, monospace; }
  .meta { color: var(--ink-3); }
  section { border-top: 1px solid var(--rule); padding-top: 8px; margin-top: 24px; }
  table { border-collapse: collapse; width: 100%; }
  td, th { border-bottom: 1px solid var(--rule); padding: 4px 8px 4px 0; text-align: left; vertical-align: top; }
  button { font: inherit; color: var(--ink); background: transparent; border: 1px solid var(--rule); border-radius: 4px; padding: 1px 8px; cursor: pointer; }
  form.authors { margin: 0 0 12px; }
  input[type=number] { width: 4em; }
  select { font: inherit; color: var(--ink); background: transparent; border: 1px solid var(--rule); border-radius: 4px; }
  input { font: inherit; color: var(--ink); background: transparent; border: 1px solid var(--rule); border-radius: 4px; padding: 0 4px; }
</style>
</head>
<body>
<h1>Feed fixture</h1>
<p class="meta">A local RSS feed for testing Auto-publish. After adding an item, run <code>just feeds-poll</code>. Any feed name works: <code>/feeds/{name}.xml</code> is created on first read.</p>
<p><label>New feed <input id="new-feed" placeholder="my-test" size="16"></label> <button id="create">Create</button></p>
${feeds.map((f) => feedSection(f, baseUrl)).join('\n')}
<script>
  async function call(method, path, body) {
    const res = await fetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined })
    if (!res.ok) alert((await res.json().catch(() => ({}))).error ?? res.statusText)
    location.reload()
  }
  document.addEventListener('submit', (e) => {
    const form = e.target.closest('form[data-authors]')
    if (!form) return
    e.preventDefault()
    const f = new FormData(form)
    if (!confirm('Every item gets new authors in place (same guids). Reset the feed afterwards if a pipeline has already read it.')) return
    call('POST', '/feeds/' + form.dataset.authors + '/authors', {
      count: Number(f.get('count')),
      perItem: f.get('perItem'),
      maxPerItem: Number(f.get('maxPerItem')),
      byline: f.get('byline'),
    })
  })
  document.addEventListener('click', (e) => {
    const b = e.target.closest('button')
    if (!b) return
    if (b.id === 'create') return call('GET', '/feeds/' + document.getElementById('new-feed').value.trim())
    if (b.dataset.add) {
      const category = document.querySelector('[data-category="' + b.dataset.add + '"]').value.trim()
      return call('POST', '/feeds/' + b.dataset.add + '/items', { preset: b.dataset.preset, ...(category ? { category } : {}) })
    }
    if (b.dataset.authorsClear) return call('POST', '/feeds/' + b.dataset.authorsClear + '/authors', {})
    if (b.dataset.fail) return call('POST', '/feeds/' + b.dataset.fail + '/fail', JSON.parse(b.dataset.body))
    if (b.dataset.reset && confirm('New guids: every item will look new to a pipeline that has not baselined them.')) return call('POST', '/feeds/' + b.dataset.reset + '/reset')
    if (b.dataset.edit) {
      const [name, id] = b.dataset.edit.split(':')
      const title = prompt('New title (same guid)')
      if (title) return call('PATCH', '/feeds/' + name + '/items/' + id, { title })
    }
  })
</script>
</body>
</html>
`
}
