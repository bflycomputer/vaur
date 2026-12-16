import csv
import re
import sys
from pathlib import Path

if __package__:
    from . import srcinfo as metadata
else:
    import srcinfo as metadata

PACKAGES = Path(__file__).resolve().parents[1] / 'packages'
CHECKSUMS = ('b2sums', 'sha512sums', 'sha384sums', 'sha256sums', 'sha224sums', 'sha1sums', 'md5sums', 'cksums')
VCS = re.compile(r'^(git|hg|svn|bzr|fossil)\+|^git://')
COMMIT = re.compile(r'#(commit|revision)=')
SIGNATURE = re.compile(r'\.(sig|asc|sign|minisig)$', re.I)
SKIP_IN_RECIPE = re.compile(r'^\s*\w+sums(?:_\w+)?=\([^)]*SKIP', re.M)


def parse(srcinfo):
    fields = {}
    for key, value in metadata.fields(srcinfo):
        fields.setdefault(key, []).append(value)
    return fields


def remote_sources(fields):
    for key, entries in fields.items():
        if key != 'source' and not key.startswith('source_'):
            continue
        arch = key[len('source'):]
        columns = [fields[name + arch] for name in CHECKSUMS if name + arch in fields]
        for index, entry in enumerate(entries):
            url = entry.split('::', 1)[-1]
            if '://' in url:
                yield url, any(index < len(c) and c[index] != 'SKIP' for c in columns)


def is_pinned(url, checksummed):
    if checksummed:
        return True
    if VCS.match(url):
        return bool(COMMIT.search(url))
    return bool(SIGNATURE.search(url.split('?', 1)[0]))


def uncommented(text):
    return '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))


def status(name, srcinfo, pkgbuild):
    fields = parse(srcinfo)
    sources = list(remote_sources(fields))
    unpinned = [url for url, checksummed in sources if not is_pinned(url, checksummed)]
    if name.endswith('-git'):
        return 'git', unpinned
    if unpinned:
        return 'unpinned', unpinned
    if SKIP_IN_RECIPE.search(uncommented(pkgbuild)) and not any('SKIP' in values for values in fields.values()):
        return 'mismatch', []
    return ('pinned' if sources else 'local'), []


def located(path):
    if (path / 'review.toml').is_file() and (path / 'recipe').is_dir():
        return path.name, path / 'recipe'
    if path.name == 'recipe' and (path.parent / 'review.toml').is_file():
        return path.parent.name, path
    return path.name, path


def main(paths):
    recipes = [located(Path(p).resolve()) for p in paths] or sorted(located(d) for d in PACKAGES.glob('*/*') if d.is_dir())
    out = csv.writer(sys.stdout, lineterminator='\n')
    out.writerow(['package', 'status', 'unpinned'])
    for name, directory in recipes:
        changed = directory.parent / 'changes' / '.SRCINFO'
        packaged = (directory.parent / 'review.toml').is_file()
        srcinfo = changed if packaged and changed.is_file() else directory / '.SRCINFO'
        pkgbuild = directory / 'PKGBUILD'
        if srcinfo.is_file():
            recipe = pkgbuild.read_text(errors='replace') if pkgbuild.is_file() else ''
            result, unpinned = status(name, srcinfo.read_text(errors='replace'), recipe)
            out.writerow([name, result, ' '.join(unpinned)])


if __name__ == '__main__':
    main(sys.argv[1:])
