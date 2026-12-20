import { clean } from './brain'

type Heredoc = { tag: string; isStripped: boolean }

/**
 * The words of each simple command in a shell line, quotes taken off, or null
 * when the line holds something this cannot read with certainty: a command or
 * process substitution, an unclosed quote or heredoc.
 */
function commandsOf(line: string): string[][] | null {
  const commands: string[][] = []
  const heredocs: Heredoc[] = []
  let words: string[] = []
  let word = ''
  let isWord = false
  let i = 0

  const endWord = () => {
    if (isWord) words.push(word)
    word = ''
    isWord = false
  }
  const endCommand = () => {
    endWord()
    if (words.length > 0) commands.push(words)
    words = []
  }

  while (i < line.length) {
    const c = line[i]!
    const next = line[i + 1]

    if (c === "'") {
      const end = line.indexOf("'", i + 1)
      if (end < 0) return null
      word += line.slice(i + 1, end)
      isWord = true
      i = end + 1
    } else if (c === '"') {
      let j = i + 1
      while (j < line.length && line[j] !== '"') {
        const inner = line[j]!
        if (inner === '`' || (inner === '$' && line[j + 1] === '(')) return null
        if (inner === '\\') {
          word += line[j + 1] ?? ''
          j += 2
        } else {
          word += inner
          j += 1
        }
      }
      if (j >= line.length) return null
      isWord = true
      i = j + 1
    } else if (c === '\\') {
      if (next !== '\n') {
        word += next ?? ''
        isWord = true
      }
      i += 2
    } else if (c === '`' || ((c === '$' || c === '<' || c === '>') && next === '(')) {
      return null
    } else if (c === '#' && !isWord) {
      while (i < line.length && line[i] !== '\n') i += 1
    } else if (c === '<' && next === '<' && line[i + 2] !== '<') {
      endWord()
      i += 2
      const isStripped = line[i] === '-'
      if (isStripped) i += 1
      while (line[i] === ' ' || line[i] === '\t') i += 1
      let tag = ''
      while (i < line.length && !/[\s;|&<>()]/.test(line[i]!)) {
        if (!/['"\\]/.test(line[i]!)) tag += line[i]
        i += 1
      }
      if (tag === '') return null
      heredocs.push({ tag, isStripped })
    } else if (c === '\n') {
      endCommand()
      i += 1
      for (const { tag, isStripped } of heredocs.splice(0)) {
        for (;;) {
          if (i >= line.length) return null
          const eol = line.indexOf('\n', i)
          const text = line.slice(i, eol < 0 ? line.length : eol)
          i = eol < 0 ? line.length : eol + 1
          if ((isStripped ? text.replace(/^\t+/, '') : text) === tag) break
        }
      }
    } else if (c === ' ' || c === '\t') {
      endWord()
      i += 1
    } else if (
      c === ';' ||
      c === '|' ||
      c === '(' ||
      c === ')' ||
      (c === '&' && line[i - 1] !== '>' && line[i - 1] !== '<' && next !== '>')
    ) {
      endCommand()
      i += 1
    } else {
      word += c
      isWord = true
      i += 1
    }
  }
  if (heredocs.length > 0) return null
  endCommand()

  return commands
}

const isBrain = (word: string) => word === 'brain' || word.endsWith('/brain')

/**
 * What a shell line saves: a `record` (`brain add ...`), a `task` (`brain task
 * add ...`), or null. Only a line with exactly one `brain` word in it counts,
 * standing where a command stands (after `cd x &&`, a pipe, `NAME=value`), so
 * a line that merely mentions the words, or that could print another brain
 * command's lines first, saves nothing here.
 */
export function savesWhat(line: string): 'record' | 'task' | null {
  const commands = commandsOf(line)
  if (commands === null) return null
  if (commands.flat().filter(isBrain).length !== 1) return null

  for (const words of commands) {
    let at = 0
    while (/^[A-Za-z_][A-Za-z0-9_]*=/.test(words[at] ?? '')) at += 1
    if (!isBrain(words[at] ?? '')) continue

    let args = words.slice(at + 1)
    if (args.includes('--json')) return null
    while (args[0] === '--owner') args = args.slice(1)
    if (args[0] === 'add') return 'record'

    return args[0] === 'task' && args[1] === 'add' ? 'task' : null
  }

  return null
}

const TAGS = / {2}:(?:[^\s:]+:)+$/
const AFTER_TASK_TITLE = / {2,}(?=(?:due|sched|repeats|waiting on|by) |:)/

/**
 * The record a successful add printed, as a toast says it: from a line such
 * as `90c400c7  memory     title  :tags:` (an added record) or `task:20260109-101500 [A]
 * next      title  due 2026-10-20  :tags:  by who` (an added task). Null when
 * the output holds no such line.
 */
export function savedIn(output: string, what: 'record' | 'task'): string | null {
  for (const line of output.split('\n')) {
    if (what === 'record') {
      const found = /^([0-9a-f]{8}) {2}([a-z][a-z-]*) +\*?(\S.*)$/.exec(line)
      if (found) return toast(`${found[2]} ${found[1]}`, (found[3] ?? '').replace(TAGS, ''))
    } else {
      const found =
        /^(task:(?:\d{8}-\d{6}|\d+)) +(?:\[[ABC]\] +)?(?:todo|next|waiting|hold|someday|done|cancelled) +(\S.*)$/.exec(line)
      if (found) return toast(found[1] ?? '', (found[2] ?? '').split(AFTER_TASK_TITLE)[0] ?? '')
    }
  }

  return null
}

function toast(label: string, title: string): string {
  const one = clean(title).replace(/\s+/g, ' ').trim()

  return `Saved ${label}: ${one.length > 100 ? `${one.slice(0, 99)}…` : one}`
}
