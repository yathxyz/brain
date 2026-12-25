import type { BrainAgenda, BrainDated, BrainRecord, BrainSearch, BrainTask } from '../types'

// brain's JSON is read for the few fields the pane draws and the rest dropped
// at once, so state holds no record bodies it does not show.
type Raw = { [key: string]: any }

export const SEARCH_LIMIT = 30
export const BODY_LIMIT = 3000

/** A record's text made safe to draw: no escape or other control character, nothing invisible, no bidi override. */
export function clean(text: string): string {
  return text
    .replace(/\t/g, '  ')
    .replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\ufeff]/g, '')
}

const oneLine = (text: unknown) => clean(String(text ?? '')).replace(/\s+/g, ' ').trim()

const date = (stamp: unknown) => String(stamp ?? '').slice(0, 10)

const task = (raw: Raw): BrainTask => ({
  ref: raw.number == null ? String(raw.id).slice(-8) : `task:${raw.number}`,
  id: String(raw.id),
  priority: String(raw.props?.priority ?? ''),
  state: String(raw.props?.state ?? 'todo'),
  title: oneLine(raw.title),
})

const dated = (raw: Raw): BrainDated => ({ ...task(raw), why: String(raw.why ?? '') })

export function parseAgenda(json: string): BrainAgenda {
  const raw: Raw = JSON.parse(json)

  return {
    kind: 'agenda',
    overdue: raw.overdue.map((t: Raw) => ({ ...dated(t), day: String(t.day ?? '') })),
    days: raw.dated.map((day: Raw) => ({ date: String(day.date), tasks: day.tasks.map(dated) })),
    next: raw.next.map(task),
  }
}

export function parseSearch(json: string, words: string): BrainSearch {
  const raw: Raw = JSON.parse(json)
  const rows = raw.results.map((r: Raw) => ({
    id: String(r.id),
    date: date(r.updated_at),
    kind: oneLine(r.kind),
    title: oneLine(r.title),
  }))

  return { kind: 'search', words, rows, isFull: rows.length >= SEARCH_LIMIT }
}

const cut = (text: string, length: number) => (text.length > length ? `${text.slice(0, length - 1)}…` : text)

export function parseRecord(json: string): BrainRecord {
  const raw: Raw = JSON.parse(json)
  if (typeof raw?.id !== 'string' || (raw.title != null && typeof raw.title !== 'string')) throw new Error('its answer is not a record')
  const ids = (raw.identifiers ?? []).map((i: Raw) => cut(oneLine(`${i.scheme}:${i.value}`), 60))
  const props = Object.entries(raw.props ?? {}).map(
    ([key, value]) => `${oneLine(key)} ${cut(oneLine(typeof value === 'string' ? value : JSON.stringify(value)), 80)}`,
  )
  const tags = (raw.tags ?? []).map(oneLine)
  const facts = [
    `${oneLine(raw.kind)}  trust ${oneLine(raw.trust)}  revision ${oneLine(raw.revision)}`,
    `${[String(raw.id).slice(-8), ...ids].join(' ')}  updated ${date(raw.updated_at)}`,
    ...(tags.length > 0 ? [`tags ${tags.join(' ')}`] : []),
    ...(props.length > 0 ? [props.join('  ')] : []),
  ]
  const links: Raw[] = raw.links ?? []
  // `rel` already reads from this record's side: `about` going out, `linked from` coming in.
  const shown = links
    .slice(0, 8)
    .map((l: Raw) => `${oneLine(l.rel)} ${String(l.id).slice(-8)} ${oneLine(l.kind)} ${cut(oneLine(l.title), 80)}`)
  if (links.length > shown.length) shown.push(`${links.length - shown.length} more links not shown`)

  const body = clean(String(raw.body ?? ''))
  let end = BODY_LIMIT
  const last = body.charCodeAt(end - 1)
  if (last >= 0xd800 && last <= 0xdbff) end -= 1

  return {
    title: oneLine(raw.title) || '(untitled)',
    facts,
    body: body.slice(0, end),
    hiddenChars: Math.max(0, body.length - end),
    links: shown,
  }
}
