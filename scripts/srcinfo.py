"""Check a recipe's .SRCINFO against makepkg in a sandbox."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from multiprocessing.pool import ThreadPool
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / 'packages'
RESULTS = ROOT / 'local' / 'srcinfo.jsonl'
VERSION_KEYS = ('epoch', 'pkgver', 'pkgrel')
CONFIG = b'''CARCH=x86_64
CHOST=x86_64-pc-linux-gnu
PKGEXT=.pkg.tar.zst
SRCEXT=.src.tar.gz
BUILDDIR=/tmp
PKGDEST=/tmp
SRCDEST=/tmp
'''


class InvalidRecipe(ValueError):
    pass


class Different(InvalidRecipe):
    pass


def fields(text, *, strict=False):
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, separator, value = line.partition('=')
        key = key.strip()
        if strict and (not separator or not re.fullmatch(r'[a-zA-Z0-9_]+', key) or '\0' in line):
            raise InvalidRecipe('malformed .SRCINFO field')
        if separator:
            yield key, value.strip()


def parse_srcinfo(text, *, expected_base=None):
    """Check the section structure on intake. Existing packages can still be read during migration."""
    strict = expected_base is not None
    base, packages, current = {}, {}, None
    for key, value in fields(text, strict=strict):
        if strict and current is None and key != 'pkgbase':
            raise InvalidRecipe('missing initial pkgbase')
        match key:
            case 'pkgbase':
                if strict and (current is not None or value != expected_base):
                    raise InvalidRecipe('unexpected or duplicate pkgbase')
                current = base
            case 'pkgname':
                if strict and (value in packages or not re.fullmatch(r'[a-zA-Z0-9+_@][a-zA-Z0-9+_.@-]*', value)):
                    raise InvalidRecipe('invalid or duplicate pkgname')
                current = packages.setdefault(value, {})
            case _ if key in VERSION_KEYS:
                if strict and (current is not base or key in base or not value):
                    raise InvalidRecipe(f'invalid or misplaced {key}')
                base.setdefault(key, []).append(value)
            case _ if current is not None:
                current.setdefault(key, [])
                if value or strict:
                    current[key].append(value)
    if strict and (not packages or not version(base)):
        raise InvalidRecipe('missing package name or version')
    return base, list(packages.items())


def version(base):
    if any(len(set(base.get(key, ()))) > 1 for key in VERSION_KEYS):
        return None
    epoch, pkgver, pkgrel = ((base.get(key) or [''])[0] for key in VERSION_KEYS)
    if not pkgver or not pkgrel:
        return None
    return ('' if epoch in ('', '0') else epoch + ':') + pkgver + '-' + pkgrel


def generate(recipe, *, offline=False, timeout=None, lint=True):
    """Run makepkg in a fresh sandbox. Never expose the metadata being checked."""
    if recipe.is_symlink() or (recipe / 'PKGBUILD').is_symlink() or not (recipe / 'PKGBUILD').is_file():
        raise InvalidRecipe('expected a regular PKGBUILD')
    command = [
        '/usr/bin/bwrap', '--unshare-all', '--unshare-user', '--disable-userns',
        '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--hostname', 'vaur',
        '--ro-bind', '/usr/bin', '/usr/bin', '--ro-bind', '/usr/lib', '/usr/lib',
        '--ro-bind', '/usr/share', '/usr/share', '--symlink', 'bin', '/usr/sbin',
        '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/bin', '/sbin',
        '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib', '/lib64',
        '--dev', '/dev', '--proc', '/proc', '--size', '16777216', '--tmpfs', '/tmp',
        '--ro-bind-data', '0', '/etc/makepkg.conf', '--dir', '/recipe',
    ]
    if not offline:
        command.append('--share-net')
        for path in ('/etc/resolv.conf', '/etc/ssl/certs/ca-certificates.crt', '/etc/ssl/cert.pem',
                     '/etc/ssl/certs/ca-bundle.crt'):
            command.extend(['--ro-bind-try', path, path])
    for path in recipe.absolute().iterdir():
        if path.name in ('.SRCINFO', '.git'):
            continue
        target = '/recipe/' + path.name
        if path.is_symlink():
            command.extend(['--symlink', str(path.readlink()), target])
        elif path.is_file() or path.is_dir():
            command.extend(['--ro-bind', str(path), target])
        else:
            raise InvalidRecipe('unsupported recipe file')
    command.extend([
        '--remount-ro', '/', '--chdir', '/recipe', '--',
        '/usr/bin/prlimit', '--as=536870912', '--fsize=2097152', '--core=0',
        '--nproc=64', '--nofile=128',
    ])
    if timeout is not None:
        command.append(f'--cpu={timeout}')
    command.extend(['--', '/usr/bin/makepkg', '--printsrcinfo'])
    env = dict(PATH='/usr/bin', HOME='/tmp', LC_ALL='C.UTF-8', TZ='UTC')
    if not lint:
        env['MAKEPKG_LINT_PKGBUILD'] = '0'
    # Regular files let the file-size limit bound output from the untrusted shell.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.run(command, input=CONFIG, env=env, stdout=output, stderr=errors, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise InvalidRecipe(f'makepkg timed out after {timeout}s') from None
        output.seek(0)
        if not proc.returncode:
            return output.read()
        errors.seek(0)
        message = errors.read().decode(errors='replace').strip()
        if message.startswith('bwrap:'):
            raise RuntimeError(message)
        message = message or output.read().decode(errors='replace').strip()
        raise InvalidRecipe(f'makepkg exited with status {proc.returncode}' + (message and ': ' + message[-500:]))


def check(name, recipe, *, offline=False, timeout=None, lint=True):
    path = recipe / '.SRCINFO'
    if recipe.is_symlink() or path.is_symlink() or not path.is_file():
        raise InvalidRecipe('expected a regular .SRCINFO')
    stored = path.read_bytes()
    if generate(recipe, offline=offline, timeout=timeout, lint=lint) != stored:
        raise Different('bytes differ')
    try:
        text = stored.decode()
    except UnicodeDecodeError:
        raise InvalidRecipe('invalid UTF-8 in .SRCINFO') from None
    base, _ = parse_srcinfo(text, expected_base=name)
    return text, version(base)


def inspect(path, *, offline=False, timeout=None, lint=True):
    if path.name == 'recipe' and (path.parent / 'review.toml').is_file():
        path = path.parent
    recipe = path / 'recipe' if (path / 'review.toml').is_file() else path
    try:
        check(path.name, recipe, offline=offline, timeout=timeout, lint=lint)
        return 'identical', ''
    except Different as error:
        return 'different', str(error)
    except InvalidRecipe as error:
        return 'failed', str(error)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='*', type=Path, help='package or recipe directories (default: all packages)')
    parser.add_argument('-j', '--jobs', type=int, default=8)
    parser.add_argument('--lint', action=argparse.BooleanOptionalAction,
                        default=os.environ.get('MAKEPKG_LINT_PKGBUILD') != '0',
                        help='run makepkg PKGBUILD checks (default: on unless MAKEPKG_LINT_PKGBUILD=0)')
    parser.add_argument('--offline', action='store_true', help='isolate the network (default: share host network)')
    parser.add_argument('--timeout', type=int, metavar='SECONDS',
                        help='limit elapsed time per recipe and CPU time per process (default: unlimited)')
    parser.add_argument('-o', '--output', type=Path,
                        help=f'append results to this JSON Lines file and skip packages checked in the same lint mode '
                             f'(default when checking all packages: {RESULTS})')
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    if args.timeout is not None and args.timeout < 1:
        parser.error('--timeout must be positive')
    paths = args.paths or sorted(PACKAGES.glob('*/*'))
    if not paths:
        parser.error('no packages found')
    output = args.output or (None if args.paths else RESULTS)
    done, file = {}, None
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        file = output.open('a+', buffering=1)
        file.seek(0)
        for line in file:
            record = json.loads(line)
            if record.get('lint', True) == args.lint:
                done[record['path']] = record['status']
    counts = Counter(done[str(path)] for path in paths if str(path) in done)
    todo = [path for path in paths if str(path) not in done]
    if output:
        print(f'Saving results to {output}: {counts.total()} already recorded, {len(todo)} to check',
              file=sys.stderr)

    def timed(path):
        start = time.monotonic()
        status, reason = inspect(path, offline=args.offline, timeout=args.timeout, lint=args.lint)
        record = dict(path=str(path), status=status, reason=reason, seconds=round(time.monotonic() - start, 2))
        if not args.lint:
            record['lint'] = False
        return record

    with ThreadPool(args.jobs) as pool:
        for record in pool.imap_unordered(timed, todo):
            counts[record['status']] += 1
            if file:
                file.write(json.dumps(record) + '\n')
            if record['reason']:
                print(f"{record['path']}: {record['reason']!a}", flush=True)
            if counts.total() % 1000 == 0:
                print(f'Checked {counts.total()}/{len(paths)}', file=sys.stderr)
    print(f"{counts['identical']} identical, {counts['different']} different, {counts['failed']} failed",
          file=sys.stderr)
    return int(counts.total() != counts['identical'])


if __name__ == '__main__':
    sys.exit(main())
