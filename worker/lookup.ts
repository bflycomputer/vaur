import { Buffer } from 'node:buffer'
import { inflateRawSync } from 'node:zlib'

interface Table {
  bytes: Buffer
  at: Uint32Array
}

interface Header {
  generation: number
  group: number
  sections: Record<string, [number, number]>
}

const lower = (text: string): string => text.replace(/[A-Z]+/g, (found) => found.toLowerCase())

const like = (pattern: string): RegExp =>
  new RegExp(`^${lower(pattern).replace(/[\\^$.*+?()[\]{}|/]/g, '\\$&').replace(/%/g, '.*').replace(/_/g, '.')}$`, 'su')

const size = (table: Table): number => table.at.length - 1

const entry = (table: Table, index: number): string => table.bytes.toString('utf8', table.at[index], table.at[index + 1])

function find(table: Table, text: string): number {
  const key = Buffer.from(text)
  let low = 0
  let high = size(table)
  while (low < high) {
    const middle = (low + high) >> 1
    const order = table.bytes.compare(key, 0, key.length, table.at[middle], table.at[middle + 1])
    if (order === 0) return middle
    if (order < 0) low = middle + 1
    else high = middle
  }
  return -1
}

function holder(table: Table, position: number): number {
  let low = 0
  let high = size(table)
  while (high - low > 1) {
    const middle = (low + high) >> 1
    if ((table.at[middle] ?? 0) <= position) low = middle
    else high = middle
  }
  return low
}

function containing(table: Table, arg: string): number[] {
  const hits: number[] = []
  const pattern = lower(arg)
  if (/[%_]/.test(pattern)) {
    const wanted = like(`%${pattern}%`)
    for (let index = 0; index < size(table); index++) if (wanted.test(entry(table, index))) hits.push(index)
    return hits
  }
  const needle = Buffer.from(pattern)
  for (let found = table.bytes.indexOf(needle); found !== -1;) {
    const index = holder(table, found)
    const end = table.at[index + 1] ?? 0
    const inside = found + needle.length <= end
    if (inside) hits.push(index)
    found = table.bytes.indexOf(needle, inside ? end : found + 1)
  }
  return hits
}

export class Lookup {
  readonly generation: number
  private readonly group: number
  private readonly rows: Table
  private readonly names: Table
  private readonly owners: Uint32Array
  private readonly descriptions: Table
  private readonly keys: Table
  private readonly spans: Uint32Array
  private readonly links: Uint32Array
  private readonly bases: Table
  private readonly heads: Buffer

  constructor(buffer: ArrayBuffer) {
    const length = new DataView(buffer).getUint32(0, true)
    const header = JSON.parse(Buffer.from(buffer, 4, length).toString()) as Header
    const span = (name: string): [number, number] => {
      const [offset, bytes] = header.sections[name] ?? [NaN, NaN]
      return [4 + length + offset, bytes]
    }
    const bytes = (name: string): Buffer => Buffer.from(buffer, ...span(name))
    const words = (name: string): Uint32Array => new Uint32Array(buffer, span(name)[0], span(name)[1] / 4)
    const table = (name: string): Table => ({ bytes: bytes(name), at: words(`${name}.at`) })
    this.generation = header.generation
    this.group = header.group
    this.rows = table('rows')
    this.names = table('names')
    this.owners = words('owners')
    this.descriptions = table('descriptions')
    this.keys = table('keys')
    this.spans = words('spans')
    this.links = words('links')
    this.bases = table('bases')
    this.heads = bytes('heads')
  }

  private linked(kind: string, value: string): number[] {
    const key = find(this.keys, `${kind} ${lower(value)}`)
    return key < 0 ? [] : [...this.links.subarray(this.spans[key], this.spans[key + 1])]
  }

  private owned(hits: number[]): number[] {
    return hits.map((hit) => this.owners[hit] ?? -1)
  }

  named(names: string[]): number[] {
    const found = this.owned(names.map((name) => find(this.names, lower(name))).filter((hit) => hit >= 0))
    return [...new Set(found)].sort((a, b) => a - b)
  }

  search(by: string, arg: string): number[] {
    const found = by === 'name' ? this.owned(containing(this.names, arg))
      : by === 'name-desc' ? [...this.owned(containing(this.names, arg)), ...containing(this.descriptions, arg)]
      : by === 'provides' ? [...this.linked(by, arg), ...this.named([arg])]
      : this.linked(by, arg)
    return [...new Set(found)].sort((a, b) => a - b)
  }

  read(packages: number[], column: 0 | 1): string[] {
    let group = -1
    let lines = Buffer.alloc(0)
    return packages.map((index) => {
      if (Math.floor(index / this.group) !== group) {
        group = Math.floor(index / this.group)
        lines = inflateRawSync(this.rows.bytes.subarray(this.rows.at[group], this.rows.at[group + 1]))
      }
      let start = 0
      for (let skipped = index % this.group; skipped > 0; skipped--) start = lines.indexOf(10, start) + 1
      const tab = lines.indexOf(9, start)
      const end = lines.indexOf(10, tab)
      return column === 0 ? lines.toString('utf8', start, tab) : lines.toString('utf8', tab + 1, end < 0 ? lines.length : end)
    })
  }

  suggest(bases: boolean, prefix: string): string[] {
    const table = bases ? this.bases : this.names
    const wanted = like(`${prefix}%`)
    const found: string[] = []
    for (let index = 0; index < size(table) && found.length < 20; index++) {
      const name = entry(table, index)
      if (wanted.test(lower(name))) found.push(bases ? name : (JSON.parse(this.read(this.owned([index]), 0)[0] ?? '{}') as { Name: string }).Name)
    }
    return found
  }

  head(base: string): string | null {
    const index = find(this.bases, base)
    return index < 0 ? null : this.heads.toString('hex', index * 20, index * 20 + 20)
  }
}
