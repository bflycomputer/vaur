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


def served_tree(package):
    refs = download(f'{quote(package)}.git/info/refs') or b''
    ref = re.fullmatch(rb'([0-9a-f]{40})\trefs/heads/master\n', refs)
    if not ref:
        return None
    commit_id = ref[1].decode()
    packed = download(f'{quote(package)}.git/objects/{commit_id[:2]}/{commit_id[2:]}')
    try:
        commit = zlib.decompress(packed or b'')
    except zlib.error:
        return None
    if hashlib.sha1(commit).hexdigest() != commit_id:
        return None
    tree = re.match(rb'commit \d+\0tree ([0-9a-f]{40})\n', commit)
    return tree and tree[1].decode()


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
    if tree in aur('log', '--format=%T', f'refs/heads/{package}'):
        return 'older'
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
    results = [compare(package, tree, latest) for package, tree in zip(packages, trees)]
    failed = [(package, result) for package, result in zip(packages, results) if result not in ('latest', 'older')]
    for package, result in failed:
        print(f'{package}: {result}')
    counts = Counter(results)
    print(f'{len(packages)} checked, {counts["latest"]} latest, {counts["older"]} older, {len(failed)} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
