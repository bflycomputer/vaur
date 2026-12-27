import re
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import source_pins, srcinfo
else:
    import source_pins
    import srcinfo

UPDATE_PKGBUILD = '''
source /usr/share/devtools/lib/util/pkgbuild.sh
WORKDIR=$PWD
makepkg_generate_integrity() { echo "$SUMS"; }
pkgver=$1
pkgrel=$2
pkgbuild_set_pkgver "$3"
pkgbuild_set_pkgrel 1
pkgbuild_update_checksums /dev/null
'''


def is_bump(published, recipe):
    return (other_files(published) == other_files(recipe)
            and source_layout(published) == source_layout(recipe)
            and only_version_changed(published, recipe))


def metadata(recipe):
    return srcinfo.parse_srcinfo((recipe / '.SRCINFO').read_text())


def other_files(recipe):
    return {path.relative_to(recipe): path.readlink() if path.is_symlink()
            else (path.stat().st_mode & 0o100, path.read_bytes())
            for path in recipe.rglob('*') if path.is_symlink() or path.is_file()
            if path.relative_to(recipe) not in (Path('PKGBUILD'), Path('.SRCINFO'))}


def source_layout(recipe):
    base, packages = metadata(recipe)
    hosts = {key: [source.split('::', 1)[-1].split('/')[:3] for source in values]
             for key, values in base.items() if key.startswith('source')}
    skipped = {key: [value == 'SKIP' for value in values] for key, values in base.items() if 'sums' in key}
    unpinned_urls = {url for url, checksummed in source_pins.remote_sources(base)
                     if not source_pins.is_pinned(url, checksummed)}
    unpinned = [source for key, sources in base.items() if key.startswith('source')
                for source in sources if source.split('::', 1)[-1] in unpinned_urls]
    return [name for name, _ in packages], base.get('epoch'), base.get('arch'), hosts, skipped, unpinned


def only_version_changed(published, recipe):
    old, new = metadata(published)[0], metadata(recipe)[0]
    versions = old['pkgver'][0], old['pkgrel'][0], new['pkgver'][0]
    checksums = [value for key, values in new.items() if 'sums' in key for value in values]
    if (new['pkgrel'] != ['1'] or not all(re.fullmatch(r'[a-zA-Z0-9_.+~]+', version) for version in versions)
            or not all(re.fullmatch(r'SKIP|[0-9a-f]+', checksum) for checksum in checksums)):
        return False
    with tempfile.TemporaryDirectory() as directory:
        pkgbuild = Path(directory) / 'PKGBUILD'
        pkgbuild.write_bytes((published / 'PKGBUILD').read_bytes())
        updated = subprocess.run(['/usr/bin/bash', '-c', UPDATE_PKGBUILD, 'update', *versions], cwd=directory,
                                 env={'PATH': '/usr/bin', 'HOME': directory, 'SUMS': checksum_arrays(new)},
                                 capture_output=True, timeout=60)
        return not updated.returncode and pkgbuild.read_bytes() == (recipe / 'PKGBUILD').read_bytes()


def checksum_arrays(base):
    keys = [name + arch for name in reversed(source_pins.CHECKSUMS)
            for arch in ('', *('_' + arch for arch in base.get('arch', []))) if name + arch in base]
    return '\n'.join(f'{key}=(' + ('\n' + ' ' * (len(key) + 2)).join(f"'{value}'" for value in base[key]) + ')'
                     for key in keys)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(f'Usage: {sys.argv[0]} path/to/published/recipe path/to/new/recipe')
    print('yes' if is_bump(Path(sys.argv[1]), Path(sys.argv[2])) else 'no')
