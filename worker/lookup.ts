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

export const lower = (text: string): string => text.replace(/[A-Z]+/g, (found) => found.toLowerCase())

const like = (pattern: string): RegExp =>
  new RegExp(`^${lower(pattern).replace(/[\\^$.*+?()[\]{}|/]/g, '\\$&').replace(/%/g, '.*').replace(/_/g, '.')}$`, 'su')

const size = (table: Table): number => table.at.length - 1

const entry = (table: Table, index: number): string => table.bytes.toString('utf8', table.at[index], table.at[index + 1])

const inflate = (table: Table, index: number) =>
  inflateRawSync(table.bytes.subarray(table.at[index], table.at[index + 1]))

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

function containing(table: Table, arg: string, wildcards = true): number[] {
  const hits: number[] = []
  if (!arg) return hits
  const pattern = lower(arg)
  if (wildcards && /[%_]/.test(pattern)) {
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
  readonly group: number
  readonly catalog?: Catalog
  private readonly rows: Table
  private readonly names: Table
  private readonly owners: Uint32Array
  private nameIndex?: Uint32Array
  private readonly descriptions: Table
  private readonly keys: Table
  private readonly spans: Uint32Array
  private readonly links: Uint32Array
  private readonly bases: Table
  private readonly heads: Buffer

  constructor(buffer: ArrayBufferLike) {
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
    if (header.sections.unsafe) {
      this.catalog = new Catalog(this, size(this.names), table('unsafe'), header.sections.held && table('held'),
        (name) => header.sections[name] ? words(name) : undefined)
    }
  }

  private linked(kind: string, value: string): number[] {
    const key = find(this.keys, `${kind} ${lower(value)}`)
    return key < 0 ? [] : [...this.links.subarray(this.spans[key], this.spans[key + 1])]
  }

  private owned(hits: number[]): number[] {
    return hits.map((hit) => this.owners[hit] ?? -1)
  }

  named(names: string[]): number[] {
    return this.owned(names.map((name) => find(this.names, lower(name))).filter((hit) => hit >= 0))
  }

  search(by: string, arg: string): number[] {
    const found = by === 'name' ? this.owned(containing(this.names, arg))
      : by === 'name-desc' ? [...this.owned(containing(this.names, arg)), ...containing(this.descriptions, arg)]
      : by === 'provides' ? [...this.linked(by, arg), ...this.named([arg])]
      : this.linked(by, arg)
    return [...new Set(found)].sort((a, b) => a - b)
  }

  matching(query: string, order?: Uint32Array): number[] {
    const matches = new Uint8Array(this.owners.length)
    for (const index of containing(this.names, query, false)) matches[this.owners[index]!] = 1
    for (const index of containing(this.descriptions, query, false)) matches[index] = 1
    const found: number[] = []
    if (order) {
      for (const index of order) if (matches[index]) found.push(index)
      return found
    }
    const key = Buffer.from(query)
    let low = 0
    let high = size(this.names)
    while (low < high) {
      const middle = (low + high) >> 1
      if (this.names.bytes.compare(key, 0, key.length, this.names.at[middle], this.names.at[middle + 1]) < 0) low = middle + 1
      else high = middle
    }
    for (; low < size(this.names) && entry(this.names, low).startsWith(query); low++) {
      found.push(this.owners[low]!)
      matches[this.owners[low]!] = 0
    }
    for (let i = 0; i < matches.length; i++) if (matches[i]) found.push(i)
    return found
  }

  requiredBy(name: string, provides: string[]): string[] {
    const names = new Set([name, ...provides.map((value) => value.replace(/[<>=].*$/, ''))])
    const found = new Set<number>()
    for (const value of names) for (const row of this.linked('depends', value)) found.add(row)
    if (!found.size) return []
    // Reverse the name-to-row index once so even large dependency lists need no row inflation.
    if (!this.nameIndex) {
      const indices = new Uint32Array(this.owners.length)
      this.owners.forEach((row, index) => { indices[row] = index })
      this.nameIndex = indices
    }
    const index = this.nameIndex
    const self = lower(name)
    return [...found].sort((a, b) => a - b)
      .map((row) => entry(this.names, index[row]!))
      .filter((other) => other !== self)
  }

  read(packages: number[], column: 0 | 1): string[] {
    let group = -1
    let lines = Buffer.alloc(0)
    return packages.map((index) => {
      if (Math.floor(index / this.group) !== group) {
        group = Math.floor(index / this.group)
        lines = inflate(this.rows, group)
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

interface Package {
  Name: string
  PackageBase: string
  Description: string | null
  Provides?: string[]
  PKGBUILD?: string | null
}

type Listed = Package & { Status: 'unsafe' | 'held' }

const PAGE_SIZE = 50

export const SORTS = ['votes', 'popularity', 'score'] as const
type Sort = typeof SORTS[number]
type SortOrder = (name: string) => Uint32Array | undefined

class Catalog {
  private readonly lookup: Lookup
  private readonly safeCount: number
  private readonly unsafe: Table
  private readonly held?: Table
  private rows?: Record<'all' | 'unsafe', Listed[]>
  private readonly order: SortOrder

  constructor(lookup: Lookup, safeCount: number, unsafe: Table, held: Table | undefined, order: SortOrder) {
    this.lookup = lookup
    this.safeCount = safeCount
    this.unsafe = unsafe
    this.held = held
    this.order = order
  }

  private listed(status: 'all' | 'unsafe'): Listed[] {
    const read = (table: Table | undefined, Status: Listed['Status']) => {
      const packages: Listed[] = []
      for (let i = 0; table && i < size(table); i++) {
        for (const line of inflate(table, i).toString().split('\n')) packages.push({ ...JSON.parse(line), Status })
      }
      return packages
    }
    if (!this.rows) {
      const unsafe = read(this.unsafe, 'unsafe')
      this.rows = { unsafe, all: [...unsafe, ...read(this.held, 'held')] }
    }
    return this.rows[status]
  }

  private matchingListed(packages: Listed[], query: string, order?: Uint32Array): number[] {
    const matches = (index: number) => {
      const pkg = packages[index]!
      return lower(pkg.Name).includes(query) || lower(pkg.Description ?? '').includes(query)
    }
    if (order) return Array.from(order).filter(matches)
    const starts = (index: number) => Number(lower(packages[index]!.Name).startsWith(query))
    return packages.map((_, index) => index).filter(matches).sort((a, b) => starts(b) - starts(a))
  }

  private matchingAll(query: string, order?: Uint32Array): number[] {
    const listed = this.matchingListed(this.listed('all'), query)
    const found = [...this.lookup.matching(query), ...listed.map((index) => index + this.safeCount)]
    if (!order) return found
    const hits = new Set(found)
    return Array.from(order).filter((index) => hits.has(index))
  }

  list(query: string, status: 'all' | 'safe' | 'unsafe', requested: number, sort?: Sort, descending = false) {
    const order = sort ? this.order(`${status}.${sort}`) : undefined
    const listed = status === 'safe' ? [] : this.listed(status)
    const safe = status === 'unsafe' ? 0 : this.safeCount
    const matches = !query ? order
      : status === 'all' ? this.matchingAll(query, order)
      : status === 'unsafe' ? this.matchingListed(listed, query, order) : this.lookup.matching(query, order)
    const total = matches?.length ?? safe + listed.length
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))
    const page = Math.min(requested, pages)
    const start = (page - 1) * PAGE_SIZE
    const end = Math.min(start + PAGE_SIZE, total)
    const indices = Array.from({ length: end - start }, (_, i) =>
      matches?.[order && descending ? total - 1 - start - i : start + i] ?? start + i)
    const briefs = this.lookup.read(indices.filter((index) => index < safe), 0)
    let read = 0
    const rows = indices.map((index) => {
      if (index < safe) return { ...JSON.parse(briefs[read++]!) as Package, Status: 'safe' as const }
      const { PKGBUILD: _, ...pkg } = listed[index - safe]!
      return pkg
    })
    return { rows, total, page, pages }
  }

  get(name: string) {
    const [index] = this.lookup.named([name])
    const key = lower(name)
    const pkg = index === undefined
      ? this.listed('all').find((item) => lower(item.Name) === key)
      : { ...JSON.parse(this.lookup.read([index], 1)[0]!) as Package, Status: 'safe' as const }
    if (!pkg) return null
    return { ...pkg, RequiredBy: this.lookup.requiredBy(pkg.Name, pkg.Provides ?? []) }
  }
}
