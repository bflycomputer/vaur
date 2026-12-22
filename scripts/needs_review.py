import csv
import subprocess
import sys
from functools import cache
from pathlib import Path

if __package__:
    from . import srcinfo
else:
    import srcinfo

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / 'packages'
RUNS = ROOT / 'runs.csv'


def needs_review(recipe):
    name = recipe.name
    if is_in('held', name) or is_in('unsafe', name):
        return False
    version = recipe_version(recipe)
    if not version or (name, version) in reviewed_versions():
        return False
    return not is_in('safe', name) or is_newer(version, published_version(name))


def is_in(status, name):
    return (PACKAGES / status / name).is_dir()


def recipe_version(recipe):
    try:
        return srcinfo.check(recipe.name, recipe, timeout=60, fix=True)[1]
    except srcinfo.InvalidRecipe:
        return None


def published_metadata(name):
    package = PACKAGES / 'safe' / name
    metadata = package / 'changes' / '.SRCINFO'
    if not metadata.is_file():
        metadata = package / 'recipe' / '.SRCINFO'
    return metadata.read_text()


def published_version(name):
    return srcinfo.version(srcinfo.parse_srcinfo(published_metadata(name))[0])


def is_newer(version, published):
    return int(subprocess.check_output(['/usr/bin/vercmp', version, published])) > 0


@cache
def reviewed_versions():
    with RUNS.open(newline='') as file:
        return {(row['package'], row['version']) for row in csv.DictReader(file)}


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(f'Usage: {sys.argv[0]} path/to/package')
    print('yes' if needs_review(Path(sys.argv[1]).resolve()) else 'no')
