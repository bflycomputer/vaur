import argparse
import gzip
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import tomllib
import urllib.error
import urllib.request
import zlib
from pathlib import Path

if __package__:
    from .srcinfo import parse_srcinfo, version
else:
    from srcinfo import parse_srcinfo, version

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'local' / 'publish'
MIRROR = WORK / 'aur-commits.git'
DUMP = WORK / 'packages-meta-ext-v1.json.gz'
OUT = WORK / 'out'
PUBLISHED = WORK / 'published.sqlite'
MIRROR_URL = 'https://github.com/archlinux/aur.git'
DUMP_URL = 'https://aur.archlinux.org/packages-meta-ext-v1.json.gz'
SITE = os.environ.get('VAUR_SITE', 'https://vaur.butterfly.so')
IDENTITY = 'VAUR <vaur@butterfly.so>'

SERVED = '''
CREATE TABLE IF NOT EXISTS base (name TEXT PRIMARY KEY, head TEXT NOT NULL, tree TEXT NOT NULL, upstream TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pkg (name TEXT PRIMARY KEY COLLATE NOCASE, id INTEGER NOT NULL, base TEXT NOT NULL, descr TEXT, maintainer TEXT COLLATE NOCASE, submitter TEXT COLLATE NOCASE, info TEXT NOT NULL, brief TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rel (kind TEXT NOT NULL, value TEXT NOT NULL COLLATE NOCASE, name TEXT NOT NULL, PRIMARY KEY (kind, value, name)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS pkg_maintainer ON pkg (maintainer);
CREATE INDEX IF NOT EXISTS pkg_submitter ON pkg (submitter);
CREATE INDEX IF NOT EXISTS pkg_id ON pkg (id);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(name, descr, tokenize='trigram');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL) WITHOUT ROWID;
'''
LOCAL = '''
CREATE TABLE IF NOT EXISTS last (name TEXT PRIMARY KEY, head TEXT NOT NULL, tree TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS obj (sha TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS recipe (head TEXT PRIMARY KEY) WITHOUT ROWID;
'''
KEY_COLUMNS = {'base': 1, 'pkg': 1, 'rel': 3, 'search': 1, 'meta': 1}
LISTS = {
    'Depends': 'depends', 'MakeDepends': 'makedepends', 'CheckDepends': 'checkdepends',
    'OptDepends': 'optdepends', 'Provides': 'provides', 'Conflicts': 'conflicts',
    'Replaces': 'replaces', 'Groups': 'groups', 'License': 'license',
}
SEARCHED = {**LISTS, 'Keywords': 'keywords', 'CoMaintainers': 'comaintainers'}
EXTENDED = (*SEARCHED, 'ReviewedBy', 'Findings')
CONDITION = re.compile('[<>=]')
GROUP = 16
REGULAR = (b'100644', b'100755')


class Objects:
    def __init__(self, git_dir):
        self.proc = subprocess.Popen(
            ['git', '--git-dir', str(git_dir), 'cat-file', '--batch'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.added = {}

    def add(self, kind, body):
        sha, _ = loose(kind, body)
        self.added[sha] = sha, kind, body
        return sha

    def get(self, name):
        sha, _, path = name.partition(':')
        if sha in self.added:
            if not path:
                return self.added[sha]
            children = {child: oid for _, child, oid in tree_entries(self.added[sha][2])}
            oid = children.get(path.encode())
            return oid and self.get(oid)
        self.proc.stdin.write(name.encode() + b'\n')
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if len(header) != 3:
            return None
        body = self.proc.stdout.read(int(header[2]))
        self.proc.stdout.read(1)
        return header[0].decode(), header[1].decode(), body


def loose(kind, body):
    data = b'%s %d\0' % (kind.encode(), len(body)) + body
    return hashlib.sha1(data).hexdigest(), data


def tree_entries(body):
    pos = 0
    while pos < len(body):
        end = body.index(b'\0', pos)
        mode, name = body[pos:end].split(b' ', 1)
        yield mode, name, body[end + 1:end + 21].hex()
        pos = end + 21


class Store:
    def __init__(self, repo, shas):
        self.repo, self.shas = repo, shas

    def put(self, kind, body):
        sha, data = loose(kind, body)
        if sha not in self.shas:
            path = OUT / 'objects' / sha[:2] / sha[2:]
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(zlib.compress(data))
            self.shas.add(sha)
        return sha

    def export(self, sha):
        if sha in self.shas:
            return
        _, kind, body = self.repo.get(sha)
        if kind == 'tree':
            for mode, _, child in tree_entries(body):
                if mode != b'160000':
                    self.export(child)
        self.put(kind, body)


def recipe_trees(listing):
    trees, changes, reviews = {}, {}, {}
    for entry in listing.split(b'\0'):
        if not entry:
            continue
        meta, path = entry.split(b'\t', 1)
        parts = path.split(b'/', 3)
        if len(parts) != 4 or parts[3] not in (b'recipe', b'changes', b'review.toml'):
            continue
        mode, _, sha = meta.split()
        base = os.fsdecode(parts[2])
        if parts[3] == b'recipe' and mode == b'040000':
            trees[base] = sha.decode()
        elif parts[3] == b'changes' and mode == b'040000':
            changes[base] = sha.decode()
        elif parts[3] == b'review.toml' and mode in (b'100644', b'100755'):
            reviews[base] = sha.decode()
        else:
            raise ValueError(f'Unexpected file mode for {os.fsdecode(path)}')
    if trees.keys() != reviews.keys():
        raise ValueError(f'Unpaired recipes and reviews: {sorted(trees.keys() ^ reviews.keys())}')
    if extra := changes.keys() - trees.keys():
        raise ValueError(f'Changes without a recipe: {sorted(extra)}')
    return {base: (tree, changes.get(base), reviews[base]) for base, tree in trees.items()}


def apply_changes(repo, base, tree, changes):
    replacements = {}
    for mode, name, sha in tree_entries(repo.get(changes)[2]):
        if mode not in REGULAR:
            raise ValueError(f'{base}: changes/{os.fsdecode(name)} is not a regular file')
        replacements[name] = sha
    body = b''
    for mode, name, sha in tree_entries(repo.get(tree)[2]):
        if mode in REGULAR:
            sha = replacements.pop(name, sha)
        body += mode + b' ' + name + b'\0' + bytes.fromhex(sha)
    if replacements:
        raise ValueError(f'{base}: no regular recipe file for changes/{os.fsdecode(min(replacements))}')
    return repo.add('tree', body)


def read_review(body):
    review = tomllib.loads(body.decode())
    if unknown := review.keys() - {'score', 'reviewed_by', 'findings'}:
        raise ValueError(f'unknown keys: {sorted(unknown)}')
    score = review.get('score')
    if score is not None and (type(score) is not int or not 1 <= score <= 10):
        raise ValueError('score must be an integer from 1 to 10')
    reviewers = review.get('reviewed_by')
    findings = review.get('findings', [])
    for key, items in (('reviewed_by', reviewers), ('findings', findings)):
        if not isinstance(items, list) or not all(isinstance(s, str) and s.strip() for s in items):
            raise ValueError(f'{key} must be a list of nonempty strings')
    if not reviewers:
        raise ValueError('reviewed_by must not be empty')
    return {'Score': score, 'ReviewedBy': reviewers, 'Findings': findings}


def reviewed_recipes(repo, revision, status):
    # Read the recipe tree and its sibling review from the same Git snapshot.
    trees = recipe_trees(subprocess.check_output([
        'git', '-C', str(ROOT), 'ls-tree', '-r', '-t', '-z', revision, f'packages/{status}/']))
    parsed = {}
    for base, (tree, changes, sha) in sorted(trees.items()):
        if sha not in parsed:
            try:
                parsed[sha] = read_review(repo.get(sha)[2])
            except ValueError as error:
                raise ValueError(f'packages/{status}/{base}/review.toml: {error}') from error
        yield base, tree, changes, parsed[sha]


def upstream(mirror, base, tree):
    want = b'tree ' + tree.encode()
    queue, seen, tip = ['refs/heads/' + base], set(), None
    while queue:
        found = mirror.get(queue.pop(0))
        if not found or found[1] != 'commit' or found[0] in seen:
            continue
        sha, _, raw = found
        tip = tip or sha
        seen.add(sha)
        headers = raw.split(b'\n\n', 1)[0].split(b'\n')
        if headers[0] == want:
            return sha, raw, sha == tip
        queue += [h[7:].decode() for h in headers if h.startswith(b'parent ')]
    return None


def synthesize(raw, tree, parent):
    head, _, message = raw.partition(b'\n\n')
    kept = [line for line in head.split(b'\n') if line.split(b' ', 1)[0] in (b'author', b'committer', b'encoding')]
    lines = [b'tree ' + tree.encode()] + ([b'parent ' + parent.encode()] if parent else []) + kept
    return b'\n'.join(lines) + b'\n\n' + message


def enforcement(tree, parent, date):
    author = f'{IDENTITY} {date} +0000'
    return f'tree {tree}\nparent {parent}\nauthor {author}\ncommitter {author}\n\nRegenerate .SRCINFO\n'.encode()


def recipe_bundle(repo, tree, head, commit):
    # Four length-prefixed loose Git objects. For a pre-existing head with an
    # unknown parent, the uploader fills the empty commit slot from R2.
    sha, data = loose('commit', commit)
    parts = [zlib.compress(data) if sha == head else b'']
    for name, kind in ((tree, 'tree'), (f'{tree}:PKGBUILD', 'blob'), (f'{tree}:.SRCINFO', 'blob')):
        obj = repo.get(name)
        if not obj or obj[1] != kind:
            return None
        parts.append(zlib.compress(loose(kind, obj[2])[1]))
    return b''.join(struct.pack('<I', len(part)) + part for part in parts)


def recipe_fields(base, package):
    def field(key):
        return package[key] if key in package else base.get(key, [])

    def listed(key):
        values = list(field(key))
        for arch in base.get('arch', []):
            values += field(key + '_' + arch)
        if key == 'optdepends':
            values = [v.split(': ', 1)[0].rstrip(':').strip() for v in values]
        return list(dict.fromkeys(values))

    fields = {
        'Version': version(base),
        'Description': (field('pkgdesc') or [None])[0],
        'URL': (field('url') or [None])[0],
    }
    for key, name in LISTS.items():
        fields[key] = listed(name)
    return fields


def merged(entry, fields):
    result = dict(entry)
    for key, value in fields.items():
        if key in LISTS and {v.lower() for v in value} == {v.lower() for v in entry.get(key, [])}:
            continue
        if value or key not in LISTS:
            result[key] = value
        else:
            del result[key]
    return result


def read_recipe(repo, tree):
    srcinfo = repo.get(f'{tree}:.SRCINFO')
    return parse_srcinfo(srcinfo[2].decode(errors='replace')) if srcinfo else ({}, [])


def recipe_entries(dump, base, recipe, at_tip):
    fields, packages = recipe
    entries, missing = [], []
    for name, package in packages:
        entry = dump.get(name)
        if not entry or entry['PackageBase'] != base:
            missing.append(name)
            continue
        if not at_tip:
            overrides = recipe_fields(fields, package)
            if not overrides['Version']:
                missing.append(name)
                continue
            entry = merged(entry, overrides)
        entries.append(entry)
    return entries, missing


def read_pkgbuild(repo, tree):
    for mode, name, sha in tree_entries(repo.get(tree)[2]):
        if name == b'PKGBUILD' and mode in (b'100644', b'100755'):
            return repo.get(sha)[2].decode(errors='replace')
    return None


def listed_entries(repo, revision, status, dump, taken):
    # Removed packages can outlive their upstream branch and dump entry.
    entries, owners, skipped, repeated = {}, {}, [], set()
    for base, tree, _, review in reviewed_recipes(repo, revision, status):
        fields, packages = read_recipe(repo, tree)
        if not packages:
            skipped.append(base + ' (no package names)')
            continue
        pkgbuild = read_pkgbuild(repo, tree)
        sources = [v for k, values in fields.items() if k == 'source' or k.startswith('source_') for v in values]
        for name, package in packages:
            if fold(name) in owners:
                repeated.add(fold(name))
                continue
            owners[fold(name)] = name
            entry = dump.get(name, {})
            if entry.get('PackageBase') != base:
                entry = {}
            upstream_fields = {k: entry.get(k) for k in (
                'Maintainer', 'Submitter', 'NumVotes', 'Popularity', 'FirstSubmitted', 'LastModified')}
            entries[name] = {
                'Name': name, 'PackageBase': base, **upstream_fields,
                **recipe_fields(fields, package), **review, 'Sources': list(dict.fromkeys(sources)), 'PKGBUILD': pkgbuild,
            }
    overlap = sorted(name for name in taken if fold(name) in owners)
    if overlap and status == 'unsafe':
        raise ValueError(f'Packages in both safe and unsafe: {overlap}')
    for key in sorted(repeated):
        del entries[owners[key]]
        skipped.append(owners[key] + f' (in several {status} bases)')
    for name in overlap:
        if entries.pop(owners[fold(name)], None):
            skipped.append(owners[fold(name)] + ' (also safe or unsafe)')
    return entries, skipped


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def insert_package(db, base, entry):
    info = {'License': [], 'Keywords': [], **entry}
    brief = {k: v for k, v in info.items() if k not in EXTENDED and k != 'Submitter'}
    db.execute('INSERT INTO pkg VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (
        entry['Name'], entry['ID'], base, entry['Description'], entry['Maintainer'],
        entry['Submitter'], compact(info), compact(brief)))
    db.execute('INSERT INTO search (rowid, name, descr) VALUES (?, ?, ?)', (entry['ID'], entry['Name'], entry['Description']))
    for key, kind in SEARCHED.items():
        if kind != 'license':
            db.executemany('INSERT OR IGNORE INTO rel VALUES (?, ?, ?)', (
                (kind, CONDITION.split(value, maxsplit=1)[0], entry['Name']) for value in entry.get(key, [])))


def database(path, schema):
    db = sqlite3.connect(path)
    db.executescript(schema)
    return db


def statements(db):
    yield from (s.strip() + ';' for s in SERVED.strip().split(';') if s.strip())
    tables = {t: [row[1] for row in db.execute(f'PRAGMA main.table_info({t})')] for t in KEY_COLUMNS}
    tables['search'].insert(0, 'rowid')
    quoted = lambda columns: "||','||".join(f'quote({c})' for c in columns)
    for table, columns in tables.items():
        keys = ','.join(columns[:KEY_COLUMNS[table]])
        gone = f'SELECT {keys} FROM old.{table} EXCEPT SELECT {keys} FROM main.{table}'
        for row, in db.execute(f'SELECT {quoted(columns[:KEY_COLUMNS[table]])} FROM ({gone})'):
            yield f'DELETE FROM {table} WHERE ({keys}) = ({row});'
    for table, columns in tables.items():
        batch, size = [], 0
        names = ','.join(columns)
        insert = f'INSERT OR REPLACE INTO {table} ({names}) VALUES '
        changed = f'SELECT {names} FROM main.{table} EXCEPT SELECT {names} FROM old.{table}'
        for row, in db.execute(f'SELECT {quoted(columns)} FROM ({changed})'):
            batch.append(f'({row})')
            size += len(row.encode())
            if size > 60000:
                yield insert + ','.join(batch) + ';'
                batch, size = [], 0
        if batch:
            yield insert + ','.join(batch) + ';'


def words(values):
    return struct.pack(f'<{len(values)}I', *values)


def table(entries):
    return b''.join(entries), words(list(itertools.accumulate(map(len, entries), initial=0)))


def fold(text):
    return (text or '').encode().lower()


def grouped(lines):
    return table([zlib.compress(b'\n'.join(lines[start:start + GROUP]), 9, wbits=-15)
                  for start in range(0, len(lines), GROUP)])


def sort_orders(entries):
    columns = {'votes': [], 'popularity': [], 'score': []}
    for entry in entries:
        columns['votes'].append(entry.get('NumVotes'))
        columns['popularity'].append(entry.get('Popularity'))
        columns['score'].append(entry.get('Score'))
    # Input is in name order, so ties stay alphabetical. Missing values sort first.
    for key, values in columns.items():
        yield key, sorted(range(len(values)), key=lambda i: (values[i] is not None, values[i]))


def pack(db, path, generation, *, unsafe, held):
    rows = db.execute('SELECT name, brief, info, descr, maintainer, submitter FROM main.pkg ORDER BY name COLLATE BINARY').fetchall()
    position = {name: index for index, (name, *_) in enumerate(rows)}
    lines = [f'{brief}\t{info}'.encode() for _, brief, info, *_ in rows]
    owners = sorted(range(len(rows)), key=lambda index: fold(rows[index][0]))
    links = {}
    for kind, value, name in db.execute('SELECT kind, value, name FROM main.rel'):
        links.setdefault(kind.encode() + b' ' + fold(value), set()).add(position[name])
    for index, (*_, maintainer, submitter) in enumerate(rows):
        links.setdefault(b'maintainer ' + fold(maintainer), set()).add(index)
        if submitter is not None:
            links.setdefault(b'submitter ' + fold(submitter), set()).add(index)
    keys = sorted(links)
    bases = sorted((name.encode(), head) for name, head in db.execute('SELECT name, head FROM main.base'))

    sections = {}
    sections['rows'], sections['rows.at'] = grouped(lines)
    sections['names'], sections['names.at'] = table([fold(rows[index][0]) for index in owners])
    sections['owners'] = words(owners)
    sections['descriptions'], sections['descriptions.at'] = table([fold(descr) for _, _, _, descr, *_ in rows])
    sections['keys'], sections['keys.at'] = table(keys)
    sections['spans'] = words(list(itertools.accumulate((len(links[key]) for key in keys), initial=0)))
    sections['links'] = words([index for key in keys for index in sorted(links[key])])
    sections['bases'], sections['bases.at'] = table([name for name, _ in bases])
    sections['heads'] = b''.join(bytes.fromhex(head) for _, head in bases)

    # Unsafe rows stand alone. They have no indices in the installable tables.
    removed = [unsafe[name] for name in sorted(unsafe)]
    waiting = [held[name] for name in sorted(held)]
    sections['unsafe'], sections['unsafe.at'] = grouped([compact(entry).encode() for entry in removed])
    sections['held'], sections['held.at'] = grouped([compact(entry).encode() for entry in waiting])
    briefs = [json.loads(row[1]) for row in rows]
    for key, order in sort_orders(briefs):
        sections[f'safe.{key}'] = words(order)
    for key, order in sort_orders(removed):
        sections[f'unsafe.{key}'] = words(order)
    everything = briefs + removed + waiting
    named = sorted(range(len(everything)), key=lambda index: everything[index]['Name'])
    for key, order in sort_orders(everything[index] for index in named):
        sections[f'all.{key}'] = words([named[index] for index in order])

    layout, offset = {}, 0
    for name, data in sections.items():
        layout[name] = (offset, len(data))
        offset += len(data) + -len(data) % 4
    header = json.dumps({'generation': generation, 'group': GROUP, 'sections': layout}).encode()
    header += b' ' * (-(len(header) + 4) % 4)
    with open(path, 'wb') as handle:
        handle.write(struct.pack('<I', len(header)) + header)
        for data in sections.values():
            handle.write(data + bytes(-len(data) % 4))


def write_archives(entries):
    def write(name, data):
        with open(OUT / 'archives' / name, 'wb') as handle:
            with gzip.GzipFile(fileobj=handle, mode='wb', mtime=0) as zipped:
                zipped.write(data)

    def dumped(items):
        return ('[\n' + ',\n'.join(json.dumps(i, separators=(',', ':'), ensure_ascii=False) for i in items) + '\n]').encode()

    entries = sorted(entries, key=lambda e: e['Name'])
    write('packages.gz', ''.join(e['Name'] + '\n' for e in entries).encode())
    write('pkgbase.gz', ''.join(b + '\n' for b in sorted({e['PackageBase'] for e in entries})).encode())
    write('packages-meta-ext-v1.json.gz', dumped(entries))
    write('packages-meta-v1.json.gz', dumped({k: v for k, v in e.items() if k not in EXTENDED} for e in entries))


def build():
    shutil.rmtree(OUT, ignore_errors=True)
    (OUT / 'archives').mkdir(parents=True)
    (OUT / 'objects').mkdir()
    (OUT / 'recipes').mkdir()
    (OUT / 'lookup').mkdir()
    database(PUBLISHED, SERVED + LOCAL).close()
    db = database(OUT / 'db.sqlite', SERVED + LOCAL)
    db.execute('ATTACH ? AS old', (str(PUBLISHED),))
    last = {name: (head, tree) for name, head, tree in db.execute('SELECT name, head, tree FROM old.last')}
    previous = db.execute("SELECT coalesce(max(value), 0) FROM old.meta WHERE key = 'generation'").fetchone()[0]
    db.execute("INSERT INTO meta VALUES ('generation', ?)", (previous + 1,))
    with gzip.open(DUMP) as handle:
        dump = {p['Name']: p for p in json.load(handle)}
    repo, mirror = Objects(ROOT / '.git'), Objects(MIRROR)
    store = Store(repo, {sha for sha, in db.execute('SELECT sha FROM old.obj')})
    known = len(store.shas)
    bundled = {head for head, in db.execute('SELECT head FROM old.recipe')}
    previous_recipes = len(bundled)

    entries, unmatched, nometa, changed, counts = [], [], [], [], {'new': 0, 'updated': 0, 'unchanged': 0}
    revision = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    date = subprocess.check_output(['git', '-C', str(ROOT), 'show', '-s', '--format=%ct', revision], text=True).strip()
    for base, original, changes, review in reviewed_recipes(repo, revision, 'safe'):
        found = upstream(mirror, base, original)
        if not found:
            unmatched.append(base)
            continue
        commit, raw, at_tip = found
        tree = apply_changes(repo, base, original, changes) if changes else original
        recipe = read_recipe(repo, tree)
        named, missing = recipe_entries(dump, base, recipe, at_tip and tree == original)
        nometa += missing
        if not named:
            nometa.append(base + ' (whole package base)')
            continue
        head, old_tree = last.get(base, (None, None))
        published = None
        if tree != original:
            changed.append(base)
        if old_tree != tree:
            counts['updated' if head else 'new'] += 1
            if old_tree != original:
                store.export(original)
                published = synthesize(raw, original, head)
                head = store.put('commit', published)
            if tree != original:
                store.export(tree)
                published = enforcement(tree, head, date)
                head = store.put('commit', published)
        else:
            counts['unchanged'] += 1
        if head not in bundled:
            bundle = recipe_bundle(repo, tree, head, published or synthesize(raw, tree, None))
            if bundle is not None:
                (OUT / 'recipes' / head).write_bytes(bundle)
                bundled.add(head)
        last[base] = (head, tree)
        db.execute('INSERT INTO base VALUES (?, ?, ?, ?)', (base, head, tree, commit))
        for entry in named:
            entry = {**entry, **review}
            insert_package(db, base, entry)
            entries.append(entry)

    names = [entry['Name'] for entry in entries]
    unsafe, unsafe_skipped = listed_entries(repo, revision, 'unsafe', dump, names)
    held, held_skipped = listed_entries(repo, revision, 'held', dump, [*names, *unsafe])
    db.executemany('INSERT INTO last VALUES (?, ?, ?)', ((n, h, t) for n, (h, t) in last.items()))
    db.executemany('INSERT INTO obj VALUES (?)', ((sha,) for sha in store.shas))
    db.executemany('INSERT INTO recipe VALUES (?)', ((head,) for head in bundled))
    db.commit()
    with open(OUT / 'delta.sql', 'w') as handle:
        for statement in statements(db):
            handle.write(statement + '\n')
    removed = [n for n, in db.execute('SELECT name FROM old.base EXCEPT SELECT name FROM main.base')]
    pack(db, OUT / 'lookup' / str(previous + 1), previous + 1, unsafe=unsafe, held=held)
    db.close()
    with open(OUT / 'db.sqlite', 'rb') as source, gzip.open(OUT / 'state.sqlite.gz', 'wb', compresslevel=6) as target:
        shutil.copyfileobj(source, target)
    write_archives(entries)

    report = {'previous_generation': previous, 'generation': previous + 1, **counts, 'removed': removed,
              'packages': len(entries), 'unsafe_packages': len(unsafe), 'unsafe_skipped': unsafe_skipped,
              'held_packages': len(held), 'held_skipped': held_skipped,
              'objects': len(store.shas) - known, 'recipes': len(bundled) - previous_recipes,
              'changed': changed, 'unmatched': unmatched, 'nometa': nometa}
    (OUT / 'report.json').write_text(json.dumps(report, indent=1))
    for key, value in report.items():
        print(f'{key}: {len(value) if isinstance(value, list) else value}')
    print(f'details: {OUT / "report.json"}')


def fetch():
    WORK.mkdir(parents=True, exist_ok=True)
    if MIRROR.exists():
        subprocess.run(['git', '--git-dir', str(MIRROR), 'fetch', '--prune', '--no-tags', '--filter=tree:0',
                        MIRROR_URL, '+refs/heads/*:refs/heads/*'], check=True)
    else:
        subprocess.run(['git', 'clone', '--bare', '--no-tags', '--filter=tree:0', MIRROR_URL, str(MIRROR)], check=True)
    urllib.request.urlretrieve(DUMP_URL, DUMP)
    PUBLISHED.unlink(missing_ok=True)
    partial = PUBLISHED.with_suffix('.part')
    try:
        with urllib.request.urlopen(SITE + '/state.sqlite.gz', timeout=120) as response:
            with gzip.GzipFile(fileobj=response) as source, open(partial, 'wb') as target:
                shutil.copyfileobj(source, target)
        os.replace(partial, PUBLISHED)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        print('no published state on', SITE)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('step', choices=['fetch', 'build'])
    {'fetch': fetch, 'build': build}[parser.parse_args().step]()
