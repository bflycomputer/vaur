import gzip
import hashlib
import http.client
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path
from urllib.parse import quote

VAUR = 'https://vaur.butterfly.so'
AUR = 'https://github.com/archlinux/aur.git'
MIRROR = Path.home() / '.cache' / 'vaur' / 'aur-commits.git'


def download(path):
    for attempt in range(5):
        time.sleep(attempt)
        try:
            with urllib.request.urlopen(f'{VAUR}/{path}', timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
        except (OSError, http.client.HTTPException):
            pass
    raise RuntimeError(f'{VAUR}/{path} kept failing')


def served_object(package, object_id):
    packed = download(f'{quote(package)}.git/objects/{object_id[:2]}/{object_id[2:]}')
    try:
        data = zlib.decompress(packed or b'')
    except zlib.error:
        return None
    return data if hashlib.sha1(data).hexdigest() == object_id else None


def served_tree(package):
    refs = download(f'{quote(package)}.git/info/refs') or b''
    ref = re.fullmatch(rb'([0-9a-f]{40})\trefs/heads/master\n', refs)
    commit = ref and served_object(package, ref[1].decode())
    tree = commit and re.match(rb'commit \d+\0tree ([0-9a-f]{40})\n', commit)
    return tree and tree[1].decode()


def served_files(package, tree):
    data = served_object(package, tree) or b''
    entries = data.partition(b'\0')[2]
    files = []
    while entries:
        name, _, rest = entries.partition(b'\0')
        files.append((name, rest[:20]))
        entries = rest[20:]
    return files


def only_srcinfo_changed(package, aur_tree, tree):
    before, after = served_files(package, aur_tree), served_files(package, tree)
    if [name for name, _ in before] != [name for name, _ in after]:
        return False
    changed = [name for (name, old), (_, new) in zip(before, after) if old != new]
    return changed in ([b'100644 .SRCINFO'], [b'100755 .SRCINFO'])


RULES = {'.SRCINFO changed': only_srcinfo_changed}


def fetch_aur():
    if MIRROR.exists():
        subprocess.run(['git', '--git-dir', MIRROR, 'fetch', '--prune', '--no-tags', '--filter=tree:0',
                        AUR, '+refs/heads/*:refs/heads/*'], check=True)
    else:
        subprocess.run(['git', 'clone', '--bare', '--no-tags', '--filter=tree:0', AUR, MIRROR], check=True)


def aur(*query):
    command = ['git', '--git-dir', MIRROR, '--no-replace-objects', '--no-lazy-fetch', *query]
    return subprocess.check_output(command, text=True).splitlines()


def compare(package, tree, latest):
    if not tree:
        return 'VAUR served no valid commit'
    if package not in latest:
        return 'not an AUR package'
    if tree == latest[package]:
        return 'latest'
    history = aur('log', '--format=%T', f'refs/heads/{package}')
    if tree in history:
        return 'older'
    for result, rule in RULES.items():
        if any(rule(package, aur_tree, tree) for aur_tree in history):
            return result
    return 'not in AUR history'


def main():
    packages = gzip.decompress(download('pkgbase.gz')).decode().split()
    if not packages:
        sys.exit(f'{VAUR} lists no packages')
    print(f'Reading {len(packages)} packages from {VAUR}')
    with ThreadPoolExecutor(64) as pool:
        trees = list(pool.map(served_tree, packages))
        fetch_aur()
        latest = dict(line.split() for line in aur('for-each-ref', '--format=%(refname:strip=2) %(tree)', 'refs/heads'))
        results = list(pool.map(compare, packages, trees, repeat(latest)))
    passed = ('latest', 'older', *RULES)
    failed = [(package, result) for package, result in zip(packages, results) if result not in passed]
    for package, result in failed:
        print(f'{package}: {result}')
    counts = Counter(results)
    summary = ', '.join(f'{counts[result]} {result}' for result in passed)
    print(f'{len(packages)} checked, {summary}, {len(failed)} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
