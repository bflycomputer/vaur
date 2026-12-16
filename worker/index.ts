import { Buffer } from 'node:buffer'
import { createHash } from 'node:crypto'
import { inflateSync } from 'node:zlib'
import { Lookup, lower, SORTS } from './lookup.ts'

interface Env {
  DB: D1Database
  BUCKET: R2Bucket
}

interface Store {
  DB: D1DatabaseSession
  BUCKET: R2Bucket
  data: Lookup | null
}

const BYS = new Set([
  'name-desc', 'name', 'maintainer', 'depends', 'makedepends', 'optdepends', 'checkdepends',
  'provides', 'conflicts', 'replaces', 'groups', 'submitter', 'keywords', 'comaintainers',
])
const TYPES = new Set(['info', 'multiinfo', 'search', 'msearch', 'suggest', 'suggest-pkgbase'])
const ARCHIVES = new Set(['packages.gz', 'pkgbase.gz', 'packages-meta-v1.json.gz', 'packages-meta-ext-v1.json.gz', 'state.sqlite.gz'])
const MAX_RESULTS = 5000
const GIT = /^\/([^/]+?)(?:\.git)?\/(HEAD|info\/refs|objects\/[0-9a-f]{2}\/[0-9a-f]{38})$/
const SITE = /^\/($|packages(\/|$)|_next\/|vaur\/|fonts\/|js\/|pond\/installer\/assets\/fonts\/)/
const RPC_PATH = /^\/rpc\/v(\d+)\/(info|search|suggest)(?:\/(.+))?$/
const IMMUTABLE = 'public, max-age=31536000, immutable'
const OBJECT_HEADERS = { 'Content-Type': 'application/octet-stream', 'Cache-Control': IMMUTABLE }
const CHECK = 30_000

let lookup: Lookup | null = null
let loading: Promise<void> = Promise.resolve()
let load = ''
let due = 0

class RpcError extends Error {}

const text = (body: BodyInit | null, status = 200, headers: Record<string, string> = {}): Response =>
  new Response(body, { status, headers: { 'Content-Type': 'text/plain; charset=UTF-8', ...headers } })

function shared(found: Response): Response {
  const response = new Response(found.body, found)
  response.headers.set('Access-Control-Allow-Origin', '*')
  return response
}

const hex = (bytes: Uint8Array): string => [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('')

const rows = <T>(env: Store, sql: string, ...args: unknown[]): Promise<T[]> =>
  env.DB.prepare(sql).bind(...args).all<T>().then((found) => found.results, (error: Error) => {
    if (String(error.message).includes('no such table')) return []
    throw error
  })

function legacyArgs(query: string): string[] {
  const parts = decodeURIComponent(query.replace(/\+/g, ' ')).split('&').reverse()
    .filter((e) => e.startsWith('arg=') || e.startsWith('arg[]='))
    .map((e): [string, string] => [e.slice(0, e.indexOf('=')), e.slice(e.indexOf('=') + 1)])
  const [last] = parts
  if (!last) return []
  if (last[0] === 'arg') return [last[1]]
  const args: string[] = []
  for (const [key, value] of parts) {
    if (key !== 'arg[]') break
    args.push(value)
  }
  return args.reverse()
}

const named = (by: string): boolean => by === 'name' || by === 'name-desc'

const indexed = (arg: string): boolean => /^[\x20-\x7e]{3,}$/.test(arg) && !/[%_]/.test(arg)

async function indexedSearch(env: Store, by: string, arg: string): Promise<{ brief: string }[] | null> {
  if (!named(by) || !indexed(arg)) return null
  const phrase = `"${arg.replace(/"/g, '""')}"`
  const sql = `SELECT brief FROM pkg WHERE id IN (SELECT rowid FROM search WHERE search MATCH ?1) ORDER BY name COLLATE BINARY LIMIT ${MAX_RESULTS + 1}`
  return env.DB.prepare(sql).bind(by === 'name' ? `name : ${phrase}` : phrase).all<{ brief: string }>().then(
    (found) => found.results,
    (error: Error) => {
      if (String(error.message).includes('no such table')) return null
      throw error
    })
}

async function search(env: Store, by: string, arg: string | undefined): Promise<string[]> {
  if (by !== 'maintainer' && arg === undefined) throw new RpcError('No request type/data specified.')
  arg = arg ?? ''
  if (by !== 'maintainer' && arg.length < 2) throw new RpcError('Query arg too small.')
  if (!env.data && named(by) && !indexed(arg)) {
    await loading.catch(() => {})
    env.data = lookup
  }
  if (env.data) {
    const packages = env.data.search(by, arg)
    if (packages.length > MAX_RESULTS) throw new RpcError('Too many package results.')
    return env.data.read(packages, 0)
  }
  const related = 'name IN (SELECT name FROM rel WHERE kind = ?2 AND value = ?1)'
  const clauses: Record<string, string> = {
    name: "name LIKE '%' || ?1 || '%'",
    'name-desc': "(name LIKE '%' || ?1 || '%' OR descr LIKE '%' || ?1 || '%')",
    maintainer: arg ? 'maintainer = ?1' : 'maintainer IS NULL AND ?1 = ?1',
    submitter: 'submitter = ?1',
    provides: `(${related} OR name = ?1)`,
  }
  const where: string | undefined = clauses[by]
  const sql = `SELECT brief FROM pkg WHERE ${where ?? related} ORDER BY name COLLATE BINARY LIMIT ${MAX_RESULTS + 1}`
  const found = await indexedSearch(env, by, arg) ?? await (where && by !== 'provides'
    ? rows<{ brief: string }>(env, sql, arg)
    : rows<{ brief: string }>(env, sql, arg, by))
  if (found.length > MAX_RESULTS) throw new RpcError('Too many package results.')
  return found.map((r) => r.brief)
}

async function info(env: Store, args: unknown[]): Promise<string[]> {
  if (!args.length) throw new RpcError('No request type/data specified.')
  const names = args.filter((arg) => typeof arg === 'string' || typeof arg === 'number').map(String)
  const results = env.data ? env.data.read(env.data.named(names), 1) : await infos(env, names)
  if (results.length > MAX_RESULTS) throw new RpcError('Too many package results.')
  return results
}

async function infos(env: Store, names: string[]): Promise<string[]> {
  const found = await rows<{ name: string, info: string }>(
    env, `SELECT name, info FROM pkg WHERE name IN (SELECT value FROM json_each(?1)) LIMIT ${MAX_RESULTS + 1}`,
    JSON.stringify([...new Set(names)]))
  const known = new Map(found.map((row) => [lower(row.name), row.info]))
  return names.flatMap((name) => known.get(lower(name)) ?? [])
}

async function suggest(env: Store, table: 'pkg' | 'base', args: unknown[]): Promise<string> {
  if (!args.length) return '[]'
  if (env.data) return JSON.stringify(env.data.suggest(table === 'base', String(args[0])))
  const found = await rows<{ name: string }>(
    env, `SELECT name FROM ${table} WHERE name LIKE ?1 || '%' ORDER BY name LIMIT 20`, args[0])
  return JSON.stringify(found.map((r) => r.name))
}

async function rpcBody(env: Store, version: number | undefined, type: string | undefined, by: string, args: unknown[]): Promise<string> {
  type = type === 'info' ? 'multiinfo' : type
  const fail = (message: string): string =>
    `{"error":${JSON.stringify(message)},"resultcount":0,"results":[],"type":"error","version":${JSON.stringify(version ?? null)}}`
  if (version === undefined) return fail('Please specify an API version.')
  if (version !== 5) return fail('Invalid version specified.')
  if (!BYS.has(by)) return fail('Incorrect by field specified.')
  if (type === undefined) return fail('No request type/data specified.')
  if (!TYPES.has(type)) return fail('Incorrect request type specified.')
  try {
    if (type === 'suggest') return await suggest(env, 'pkg', args)
    if (type === 'suggest-pkgbase') return await suggest(env, 'base', args)
    const results = type === 'multiinfo' ? await info(env, args)
      : await search(env, type === 'msearch' ? 'maintainer' : by, args[0] as string | undefined)
    return `{"resultcount":${results.length},"results":[${results.join(',')}],"type":"${type}","version":5}`
  } catch (error) {
    if (error instanceof RpcError) return fail(error.message)
    throw error
  }
}

const integer = (value: string | null): number | undefined =>
  value === null || !/^-?\d+$/.test(value) ? undefined : Number(value)

async function rpc(request: Request, env: Store, url: URL): Promise<Response> {
  let version: number | undefined
  let type: string | undefined
  let by: string
  let args: unknown[]
  let callback: string | null = null
  const routed = url.pathname.match(RPC_PATH)
  if (routed) {
    version = Number(routed[1])
    type = routed[2]
    by = url.searchParams.get('by') ?? 'name-desc'
    if (request.method === 'POST') {
      const data = await request.json<{ arg?: unknown, by?: unknown }>().catch(() => ({} as { arg?: unknown, by?: unknown }))
      const sent = data.arg ?? (type === 'info' ? [] : '')
      if (type === 'info' ? !Array.isArray(sent) : typeof sent !== 'string') {
        const kind = type === 'info' ? 'array' : 'string'
        return Response.json(JSON.parse(
          `{"error":"the 'arg' parameter must be of ${kind} type","resultcount":0,"results":[],"type":"error","version":${version}}`), { status: 400 })
      }
      args = ([] as unknown[]).concat(sent)
      by = typeof data.by === 'string' ? data.by : by
    } else if (routed[3] !== undefined) {
      args = [decodeURIComponent(routed[3])]
    } else {
      args = type === 'info' ? url.searchParams.getAll('arg[]') : [url.searchParams.get('arg') ?? '']
    }
  } else {
    const form = request.method === 'POST' ? new URLSearchParams(await request.text()) : url.searchParams
    const single = form.get('arg')
    version = integer(form.get('v'))
    type = form.get('type') ?? undefined
    by = form.get('by') ?? 'name-desc'
    callback = form.get('callback')
    args = request.method === 'POST'
      ? [...(single ? [single] : []), ...form.getAll('arg[]')]
      : legacyArgs(url.search.slice(1))
  }
  let body = await rpcBody(env, version, type, by, args)
  const etag = hex(new Uint8Array(await crypto.subtle.digest('SHA-1', new TextEncoder().encode(body))))
  const headers: Record<string, string> = { 'Content-Type': 'application/json', ETag: `"${etag}"`, 'Server-Timing': (env.data ? 'memory' : 'database') + load }
  if (callback) {
    if (!/^[a-zA-Z0-9()_.]{1,128}$/.test(callback)) {
      return Response.json({ error: 'Invalid callback name.', resultcount: 0, results: [], type: 'error', version: version ?? null })
    }
    headers['Content-Type'] = 'text/javascript'
    body = `/**/${callback}(${body})`
  }
  const sent = (request.headers.get('If-None-Match') ?? '').replace(/^[\t\n\r" ]+|[\t\n\r" ]+$/g, '')
  if (sent === etag) return new Response(null, { status: 304, headers })
  return new Response(body, { headers })
}

async function head(env: Store, base: string): Promise<string | null> {
  if (env.data) return env.data.head(base)
  const found = await rows<{ head: string }>(env, 'SELECT head FROM base WHERE name = ?1', base)
  return found[0]?.head ?? null
}

const objectPath = (sha: string) => `objects/${sha.slice(0, 2)}/${sha.slice(2)}`
const objectKey = (origin: string, file: string) => new Request(`${origin}/${file}`)

function parseObject(inflated: Uint8Array) {
  const kind = new TextDecoder().decode(inflated.subarray(0, inflated.indexOf(32)))
  return { kind, body: inflated.subarray(inflated.indexOf(0) + 1) }
}

async function gitObject(env: Store, sha: string) {
  const stored = await env.BUCKET.get(objectPath(sha))
  if (!stored) return null
  const stream = stored.body.pipeThrough(new DecompressionStream('deflate'))
  return parseObject(new Uint8Array(await new Response(stream).arrayBuffer()))
}

async function recipeBundle(env: Store, tip: string) {
  const stored = await env.BUCKET.get(`recipes/${tip}`)
  if (!stored) return null
  const data = Buffer.from(await new Response(stored.body).arrayBuffer())
  const parts = []
  let offset = 0
  for (let i = 0; i < 4; i++) {
    const length = data.readUInt32LE(offset)
    offset += 4
    if (!length || offset + length > data.length) throw new Error('Invalid recipe object')
    parts.push(data.subarray(offset, offset + length))
    offset += length
  }
  if (offset !== data.length) throw new Error('Trailing recipe data')
  return parts
}

function child(tree: Uint8Array, segment: string): string | null {
  const wanted = new TextEncoder().encode(segment)
  for (let pos = 0; pos < tree.length;) {
    const space = tree.indexOf(32, pos)
    const end = tree.indexOf(0, space)
    if (space < 0 || end < 0 || end + 21 > tree.length) return null
    const name = tree.subarray(space + 1, end)
    if (name.length === wanted.length && name.every((byte, i) => byte === wanted[i])) return hex(tree.subarray(end + 1, end + 21))
    pos = end + 21
  }
  return null
}

async function plain(env: Store, base: string, path: string): Promise<Uint8Array | null> {
  const tip = await head(env, base)
  const commit = tip && await gitObject(env, tip)
  if (!commit) return null
  let sha: string | null = new TextDecoder().decode(commit.body.subarray(5, 45))
  for (const segment of path.split('/')) {
    const tree: { kind: string, body: Uint8Array } | null = await gitObject(env, sha)
    if (!tree || tree.kind !== 'tree') return null
    sha = child(tree.body, segment)
    if (!sha) return null
  }
  const blob = await gitObject(env, sha)
  return blob && blob.kind === 'blob' ? blob.body : null
}

async function recipe(env: Store, ctx: ExecutionContext, origin: string, tip: string): Promise<Response> {
  const key = new Request(`${origin}/recipe/${tip}`)
  const cached = await caches.default.match(key)
  if (cached) return cached
  // The first missing Git object starts one shared read, even if both blobs miss.
  let bundle: ReturnType<typeof recipeBundle> | undefined
  const warm = new Map<Request, Uint8Array>()
  const read = async (sha: string, index: number) => {
    const object = objectKey(origin, objectPath(sha))
    if (!bundle) {
      const hit = await caches.default.match(object)
      if (hit) return parseObject(inflateSync(new Uint8Array(await hit.arrayBuffer())))
    }
    const parts = await (bundle ??= recipeBundle(env, tip))
    if (!parts) return gitObject(env, sha) // Historical commits can predate bundles.
    const compressed = parts[index]!
    const raw = inflateSync(compressed)
    if (createHash('sha1').update(raw).digest('hex') !== sha) throw new Error('Recipe object mismatch')
    warm.set(object, compressed)
    return parseObject(raw)
  }
  const decode = (bytes: Uint8Array): string => new TextDecoder().decode(bytes)
  const commit = await read(tip, 0)
  if (commit?.kind !== 'commit') return text('not found\n', 404, { 'Cache-Control': 'no-store' })
  const header = decode(commit.body).split('\n\n', 1)[0] ?? ''
  const tree = await read(header.slice(5, 45), 1)
  const file = async (name: string, index: number): Promise<string | null> => {
    const sha = tree?.kind === 'tree' ? child(tree.body, name) : null
    const blob = sha ? await read(sha, index) : null
    return blob?.kind === 'blob' ? decode(blob.body) : null
  }
  const [PKGBUILD, srcinfo] = await Promise.all([file('PKGBUILD', 2), file('.SRCINFO', 3)])
  const sources = Array.from((srcinfo ?? '').matchAll(/^[ \t]*source(?:_\w+)?[ \t]*=[ \t]*(.*\S)/gm), (found) => found[1]!)
  const result = { PKGBUILD, Sources: srcinfo === null ? null : [...new Set(sources)] }
  const complete = PKGBUILD !== null && srcinfo !== null
  const response = Response.json(result, { headers: { 'Cache-Control': complete ? IMMUTABLE : 'no-store' } })
  if (complete) {
    for (const [object, body] of warm) {
      ctx.waitUntil(caches.default.put(object, new Response(body, { headers: OBJECT_HEADERS })))
    }
    ctx.waitUntil(caches.default.put(key, response.clone()))
  }
  return response
}

async function generation(env: Store): Promise<number> {
  const found = await rows<{ value: number }>(env, "SELECT value FROM meta WHERE key = 'generation' AND ?1 = ?1", 0)
  return found[0]?.value ?? 0
}

async function refresh(env: Store, ctx: ExecutionContext, origin: string): Promise<void> {
  const live = await generation(env)
  if (live <= (lookup?.generation ?? 0)) return
  lookup = null
  load = ''
  const started = Date.now()
  const name = `lookup/${live}`
  const key = new Request(`${origin}/${name}`)
  const cached = await caches.default.match(key)
  const size = Number(cached?.headers.get('Content-Length'))
  const stored = cached?.body && size ? { body: cached.body, size } : await env.BUCKET.get(name)
  if (!stored) return
  const { value } = await stored.body.getReader({ mode: 'byob' }).readAtLeast(stored.size, new Uint8Array(stored.size))
  if (value?.byteLength !== stored.size) return
  const loaded = new Lookup(value.buffer)
  if (loaded.generation !== live) return
  lookup = loaded
  load = `, load;dur=${Date.now() - started};desc=${cached && size ? 'cache' : 'bucket'}`
  if (!(cached && size)) {
    ctx.waitUntil(env.BUCKET.get(name).then((copy) =>
      copy && caches.default.put(key, new Response(copy.body, { headers: { 'Cache-Control': IMMUTABLE } }))))
  }
}

async function packages(params: URLSearchParams, encoded?: string): Promise<Response> {
  const status = params.get('status') ?? 'safe'
  const page = integer(params.get('page') ?? '1')
  if (status !== 'all' && status !== 'safe' && status !== 'unsafe') return Response.json({ error: 'Invalid status' }, { status: 400 })
  if (!page || page < 1 || !Number.isSafeInteger(page)) return Response.json({ error: 'Invalid page' }, { status: 400 })
  const sort = SORTS.find((key) => key === params.get('sort'))
  const order = params.get('order') ?? 'desc'
  if (params.has('sort') && !sort) return Response.json({ error: 'Invalid sort' }, { status: 400 })
  if (order !== 'asc' && order !== 'desc') return Response.json({ error: 'Invalid order' }, { status: 400 })
  let name: string | undefined
  if (encoded) {
    try {
      name = decodeURIComponent(encoded)
    } catch {
      return Response.json({ error: 'Invalid package name' }, { status: 400 })
    }
    if (name.includes('/')) return Response.json({ error: 'Invalid package name' }, { status: 400 })
  }

  await loading.catch(() => {})
  const data = lookup
  if (!data?.catalog) {
    return Response.json({ error: 'Package catalogue unavailable' }, {
      status: 503, headers: { 'Retry-After': String(CHECK / 1000), 'Cache-Control': 'no-store' },
    })
  }
  const headers = { 'Server-Timing': 'memory' + load }
  if (!name) {
    const query = lower(params.get('q')?.trim() ?? '')
    return Response.json(data.catalog.list(query, status, page, sort, order === 'desc'), { headers })
  }
  const found = data.catalog.get(name)
  if (!found) return Response.json({ error: 'Package not found' }, { status: 404 })
  const Commit = found.Status === 'safe' ? data.head(found.PackageBase) : null
  return Response.json({ ...found, Commit }, { headers })
}

export default {
  async fetch(request: Request, bindings: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url)
    const path = url.pathname
    const env: Store = {
      DB: bindings.DB.withSession(path === '/state.json' ? 'first-primary' : 'first-unconstrained'),
      BUCKET: bindings.BUCKET,
      data: lookup,
    }
    const pinned = path.match(/^\/api\/recipes\/([0-9a-f]{40})$/)
    if (pinned?.[1] && (request.method === 'GET' || request.method === 'HEAD')) {
      return shared(await recipe(env, ctx, url.origin, pinned[1]).catch(() =>
        text('recipe unavailable\n', 503, { 'Cache-Control': 'no-store' })))
    }
    if (Date.now() >= due) {
      due = Date.now() + CHECK
      loading = refresh(env, ctx, url.origin)
      ctx.waitUntil(loading)
    }
    if (!['GET', 'HEAD', 'POST'].includes(request.method)) return text('method not allowed\n', 405)
    if (/^\/rpc(\.php)?\/?$/.test(path) || RPC_PATH.test(path)) return rpc(request, env, url)
    if (request.method === 'POST') return text('method not allowed\n', 405)

    const route = path.match(/^\/api\/packages(?:\/([^/]+))?\/?$/)
    if (route) return shared(await packages(url.searchParams, route[1]))

    if (path === '/state.json') {
      return Response.json({ generation: await generation(env) }, { headers: { 'Cache-Control': 'no-store' } })
    }

    if (ARCHIVES.has(path.slice(1))) {
      const stored = await env.BUCKET.get(`archives${path}`)
      return stored ? new Response(stored.body, { headers: { 'Content-Type': 'application/gzip' } }) : text('not found\n', 404)
    }

    if (path.startsWith('/cgit/aur.git/plain/')) {
      const file = decodeURIComponent(path.slice('/cgit/aur.git/plain/'.length))
      const blob = await plain(env, url.searchParams.get('h') ?? '', file)
      if (!blob) return text('not found\n', 404)
      const name = (file.split('/').pop() ?? '').replace(/["\\\r\n]/g, '')
      return text(blob, 200, { 'Content-Disposition': `inline; filename="${name}"` })
    }

    const git = path.match(GIT)
    if (git) {
      const base = git[1] ?? ''
      const file = git[2] ?? ''
      if (file === 'HEAD') return text('ref: refs/heads/master\n')
      if (file === 'info/refs') {
        const commit = await head(env, decodeURIComponent(base))
        return commit ? text(`${commit}\trefs/heads/master\n`, 200, { 'Cache-Control': 'no-cache' }) : text('not found\n', 404)
      }
      const key = objectKey(url.origin, file)
      const cached = await caches.default.match(key)
      if (cached) return cached
      const stored = await env.BUCKET.get(file)
      if (!stored) return text('not found\n', 404)
      const response = new Response(stored.body, { headers: OBJECT_HEADERS })
      ctx.waitUntil(caches.default.put(key, response.clone()))
      return response
    }

    if (SITE.test(path)) return fetch(new URL((path === '/' ? '/vaur/index.html' : path) + url.search, 'https://www.butterfly.so'), request)

    return text('not found\n', 404)
  },
} satisfies ExportedHandler<Env>
