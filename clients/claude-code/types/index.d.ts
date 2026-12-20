export type BrainTask = {
  /** `task:20260109-101500`, or the short id when the record has no number. */
  ref: string
  /** The full id, what `brain show` is given. */
  id: string
  priority: string
  state: string
  title: string
}

export type BrainDated = BrainTask & { why: string }

export type BrainAgenda = {
  kind: 'agenda'
  overdue: (BrainDated & { day: string })[]
  days: { date: string; tasks: BrainDated[] }[]
  next: BrainTask[]
}

export type BrainRow = { id: string; date: string; kind: string; title: string }

export type BrainSearch = {
  kind: 'search'
  words: string
  rows: BrainRow[]
  isFull: boolean
}

export type BrainRecord = {
  title: string
  facts: string[]
  body: string
  hiddenChars: number
  links: string[]
}

declare module 'claude-code' {
  interface PluginState {
    brain: {
      list: Shaped<BrainAgenda | BrainSearch | null>
      record: Shaped<BrainRecord | null>
      wake: Shaped<{ text: string | null } | null>
    }
  }
}
