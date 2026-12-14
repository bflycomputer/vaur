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
  readonly site?: Site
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
    if (header.sections['site.scores']) {
      this.site = new Site(this, bytes('site.scores'), table('site.details'), table('site.unsafe'))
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

  matching(query: string): number[] {
    const matches = new Uint8Array(this.owners.length)
    for (const index of containing(this.names, query, false)) matches[this.owners[index]!] = 1
    for (const index of containing(this.descriptions, query, false)) matches[index] = 1
    const found: number[] = []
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

interface Brief {
  Name: string
  Description: string | null
  Version: string | null
  Maintainer: string | null
  NumVotes: number | null
  Popularity: number | null
  LastModified: number | null
}

interface Detail extends Brief {
  PackageBase: string
  Submitter: string | null
  FirstSubmitted: number | null
  URL: string | null
  License: string[]
  Depends?: string[]
  OptDepends?: string[]
  Provides?: string[]
  Score: number | null
  ReviewedBy: string[]
  Findings: string[]
  Sources: string[]
  CommitAuthor: string | null
}

const PAGE_SIZE = 50

function row(pkg: Brief, status: 'safe' | 'unsafe', risk: number | null) {
  return {
    name: pkg.Name, description: pkg.Description ?? '', version: pkg.Version,
    maintainer: pkg.Maintainer, votes: pkg.NumVotes, popularity: pkg.Popularity,
    lastUpdated: pkg.LastModified, status, risk,
  }
}

class Site {
  private readonly lookup: Lookup
  private readonly scores: Buffer
  private readonly details: Table
  private readonly unsafe: Table
  private removed?: Detail[]

  constructor(lookup: Lookup, scores: Buffer, details: Table, unsafe: Table) {
    this.lookup = lookup
    this.scores = scores
    this.details = details
    this.unsafe = unsafe
  }

  private unsafePackages(): Detail[] {
    if (this.removed) return this.removed
    const packages: Detail[] = []
    for (let i = 0; i < size(this.unsafe); i++) {
      for (const line of inflate(this.unsafe, i).toString().split('\n')) packages.push(JSON.parse(line))
    }
    this.removed = packages
    return packages
  }

  list(query: string, status: 'safe' | 'unsafe', requested: number) {
    const unsafe = status === 'unsafe' ? this.unsafePackages().filter((pkg) =>
      !query || lower(pkg.Name).includes(query) || lower(pkg.Description ?? '').includes(query)) : null
    const safe = status === 'safe' && query ? this.lookup.matching(query) : null
    const total = unsafe?.length ?? safe?.length ?? this.scores.length
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))
    const page = Math.min(requested, pages)
    const start = (page - 1) * PAGE_SIZE
    const end = Math.min(start + PAGE_SIZE, total)
    if (unsafe) {
      const rows = unsafe.slice(start, end).map((pkg) => row(pkg, status, pkg.Score))
      return { rows, total, page, pages }
    }
    const indices = safe?.slice(start, end) ?? Array.from({ length: end - start }, (_, i) => start + i)
    const rows = this.lookup.read(indices, 0).map((line, i) => row(JSON.parse(line), status, this.scores[indices[i]!] || null))
    return { rows, total, page, pages }
  }

  get(name: string) {
    const [index] = this.lookup.named([name])
    let pkg: Detail | undefined
    if (index === undefined) {
      const key = lower(name)
      pkg = this.unsafePackages().find((item) => lower(item.Name) === key)
      if (!pkg) return null
    } else {
      const group = Math.floor(index / this.lookup.group)
      const metadata = inflate(this.details, group).toString().split('\n')[index % this.lookup.group]!
      pkg = { ...JSON.parse(this.lookup.read([index], 1)[0]!), ...JSON.parse(metadata) } as Detail
    }
    return {
      ...row(pkg, index === undefined ? 'unsafe' : 'safe', pkg.Score),
      base: pkg.PackageBase, submitter: pkg.Submitter, firstSubmitted: pkg.FirstSubmitted,
      upstreamUrl: pkg.URL, licenses: pkg.License, depends: pkg.Depends ?? [], optDepends: pkg.OptDepends ?? [],
      requiredBy: this.lookup.requiredBy(pkg.Name, pkg.Provides ?? []),
      commitAuthor: pkg.CommitAuthor, sources: pkg.Sources, reviewedBy: pkg.ReviewedBy, findings: pkg.Findings,
    }
  }
}
