import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { BrainAgenda, BrainRecord, BrainSearch } from '../types'
import { SEARCH_LIMIT, clean, parseAgenda, parseRecord, parseSearch } from './brain'
import { savedIn, savesWhat } from './saved'

const PANE = 'brain'
const TIMEOUT_MS = 15_000

// A tag changes when the stored shape does: a value an earlier version
// stored outlives a reload and is declined.
const list = atom({ plugin: 'brain', key: 'list' } as const, null, { shape: 'list-1' })
const record = atom({ plugin: 'brain', key: 'record' } as const, null, { shape: 'record-1' })
// What `brain wake` gave for the system prompt, once asked: `text` null adds no
// section. The engine empties it at a /clear, so the next prompt asks again.
const wake = atom({ plugin: 'brain', key: 'wake' } as const, null, { shape: 'wake-1' })

type Run = { isOk: true; out: string } | { isOk: false; why: string }

const oneLine = (text: string, length: number) => {
  const line = clean(text).replace(/\s+/g, ' ').trim()

  return line.length > length ? `${line.slice(0, length - 1)}…` : line
}

/** Runs `brain` with `args` and says how it ended; never throws. */
async function brain($: EngineInterface, args: string[], cwd?: string): Promise<Run> {
  try {
    const ran = await $.process.run(['brain', ...args], { cwd, timeoutMs: TIMEOUT_MS })
    if (ran.exitCode === 0) return { isOk: true, out: ran.stdout }

    return { isOk: false, why: oneLine(ran.stderr || ran.stdout, 500) || `exit code ${ran.exitCode}` }
  } catch (error) {
    return { isOk: false, why: oneLine(String(error), 500) }
  }
}

const isInstalled = ($: EngineInterface) =>
  $.process.run(['sh', '-c', 'command -v brain'], { timeoutMs: 5_000 }).then(
    ran => ran.exitCode === 0,
    () => false,
  )

/**
 * What the session's system prompt carries from `brain wake`: its output, the
 * failure notice when it fails, null when brain is not installed or printed
 * nothing.
 */
async function wakeText($: EngineInterface): Promise<string | null> {
  const ran = await brain($, ['wake', '--max-bytes', '16000'], await $.session.cwd())
  if (ran.isOk) return ran.out.trimEnd() || null
  if (!(await isInstalled($))) return null

  return `brain wake failed (${ran.why}): memory was not loaded this session; that is not an empty memory.`
}

let loading: Promise<string | null> | undefined

// What the pane was last asked for: a slower, older answer is not drawn over it.
let asked = 0

async function showRecord($: EngineInterface, id: string) {
  const mine = ++asked
  const ran = await brain($, ['--json', 'show', id])
  let shown: BrainRecord
  try {
    if (!ran.isOk) throw new Error(ran.why)
    shown = parseRecord(ran.out)
  } catch (error) {
    shown = {
      title: 'brain could not show this record',
      facts: [],
      body: oneLine(String(error), 500),
      hiddenChars: 0,
      links: [],
    }
  }
  if (mine === asked) await update($, record, () => shown)
}

const fit = (text: string, room: number) =>
  text.length <= room ? text : `${text.slice(0, Math.max(1, room - 1))}…`

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    if (await isInstalled($)) {
      await $.command.register({
        name: 'brain',
        description: 'Show the brain agenda, or search brain, in a pane',
        argumentHint: '[words to search]',
      })
    }

    return next(e)
  })

  // A compaction, a resume and a fork each start the conversation's cache
  // over, so the next prompt composed asks brain again: a session that runs
  // for days reads what was saved since it began.
  on('classic.SessionStart', async ($, e, next) => {
    await update($, wake, () => null)

    return next(e)
  })

  // Asked once per thread, by the first prompt composed: the chain waits for
  // this hook, and the wait is not its own time, so the first request carries
  // the memory. A section's answer then stays the same, which keeps the prompt
  // cache; it is added last, on the session side of the cache boundary. A
  // /clear empties the state, and the new thread asks again.
  on('prompt.compose', async ($, e, next) => {
    const beneath = await next(e)
    if (e.traits.includes('bare')) return beneath
    let loaded = await read($, wake)
    if (loaded === null) {
      loading ??= wakeText($).finally(() => (loading = undefined))
      loaded = { text: await loading }
      await update($, wake, () => loaded)
    }
    if (loaded.text === null) return beneath
    $.ui.log(`brain: memory section of ${loaded.text.length} characters composed`, { to: 'debug' })

    return { sections: [...beneath.sections, { id: 'brain:memory', text: loaded.text, scope: 'session' }] }
  })

  on('command.run', { command: 'brain' }, async ($, e) => {
    const words = e.args.trim()
    const mine = ++asked
    const ran =
      words === ''
        ? await brain($, ['--json', 'agenda'])
        : await brain($, ['--json', 'search', '-n', String(SEARCH_LIMIT), '--', words])
    let shown: BrainAgenda | BrainSearch
    try {
      if (!ran.isOk) return { text: ran.why, isTextDisplayOnly: true }
      shown = words === '' ? parseAgenda(ran.out) : parseSearch(ran.out, words)
    } catch {
      return { text: 'its answer could not be read.', isTextDisplayOnly: true }
    }
    if (mine === asked) {
      await update($, list, () => shown)
      await update($, record, () => null)
    }
    await $.ui.open({ id: PANE, title: 'brain', focus: true })

    return {
      text:
        shown.kind === 'agenda'
          ? 'agenda opened in the pane.'
          : `${shown.rows.length} results for "${oneLine(words, 60)}" in the pane.`,
      isTextDisplayOnly: true,
    }
  })

  // A save is told from the Bash call: one `brain add` or `brain task add` in
  // the line, and a line of its output that reads like what an add prints.
  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    const ran = await next(e)
    const what = savesWhat(e.command)
    if (what !== null && ran.deny === undefined && ran.isError !== true) {
      const stdout = (ran.result as { stdout?: unknown } | undefined)?.stdout
      const text = typeof stdout === 'string' ? savedIn(stdout, what) : null
      if (text !== null) $.ui.toast(text)
    }

    return ran
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const shown = await read($, list)
    const open = await read($, record)
    const columns = e.props.bodyColumns

    if (open !== null) {
      return (
        <Box flexDirection="column">
          <Button key="back" label="Back to the list" hotkey="b" onPress={() => update($, record, () => null)} />
          <Text weight="bold">{open.title}</Text>
          {open.facts.map(fact => (
            <Text dimColor>{fact}</Text>
          ))}
          {open.links.map(link => (
            <Text dimColor>{link}</Text>
          ))}
          <Text> </Text>
          <Text>{open.body}</Text>
          {open.hiddenChars > 0 && (
            <Text dimColor>
              … {open.hiddenChars} more characters are not shown here. `brain show` prints the whole record.
            </Text>
          )}
        </Box>
      )
    }
    if (shown === null) return <Text dimColor>Nothing to show. Run /brain.</Text>

    const row = (key: string, id: string, prefix: string, title: string) => (
      <Button key={key} plain onPress={() => showRecord($, id)}>
        <Text dimColor>{prefix} </Text>
        {fit(title, columns - prefix.length - 1)}
      </Button>
    )
    const hint = <Text dimColor>Tab or arrows pick a row, Enter opens it.</Text>

    if (shown.kind === 'search') {
      const isWide = columns >= 48

      return (
        <Box flexDirection="column">
          <Text weight="bold">{fit(`Search: ${shown.words}`, columns)}</Text>
          {shown.rows.length === 0 ? <Text dimColor>Nothing found.</Text> : hint}
          {shown.rows.map(r =>
            row(`r:${r.id}`, r.id, `${r.id.slice(-8)} ${isWide ? r.date : r.date.slice(5)} ${r.kind}`, r.title),
          )}
          {shown.isFull && <Text dimColor>Only the first {SEARCH_LIMIT} results are shown.</Text>}
        </Box>
      )
    }

    const mark = (t: { ref: string; priority: string; state: string }, lead: string) =>
      [lead, t.ref, t.priority && `[${t.priority}]`, t.state !== 'todo' && t.state !== 'next' && t.state]
        .filter(Boolean)
        .join(' ')
    const lead = (why: string) => (why === 'due' ? 'due' : 'sch')
    const isEmpty = shown.overdue.length + shown.days.length + shown.next.length === 0

    return (
      <Box flexDirection="column">
        {isEmpty ? (
          <Text dimColor>Nothing due or scheduled, and no next actions.</Text>
        ) : (
          hint
        )}
        {shown.overdue.length > 0 && <Text weight="bold">Overdue</Text>}
        {shown.overdue.map(t =>
          row(`o:${t.id}`, t.id, mark(t, `${t.day.slice(5)} ${lead(t.why)}`), t.title),
        )}
        {shown.days.map(day => (
          <Box key={day.date} flexDirection="column">
            <Text weight="bold">{day.date}</Text>
            {day.tasks.map(t => row(`d:${day.date}:${t.id}`, t.id, mark(t, lead(t.why)), t.title))}
          </Box>
        ))}
        {shown.next.length > 0 && <Text weight="bold">Next actions</Text>}
        {shown.next.map(t => row(`n:${t.id}`, t.id, mark(t, ''), t.title))}
      </Box>
    )
  })
}
