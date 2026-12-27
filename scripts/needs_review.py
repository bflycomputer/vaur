import csv
import subprocess
import sys
from collections import defaultdict
from functools import cache
from pathlib import Path

if __package__:
    from . import is_bump, srcinfo
else:
    import is_bump
    import srcinfo

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / 'packages'
RUNS = ROOT / 'runs.csv'
REVIEWER = 'gpt-6.3-astra', 'xhigh', 'prompt-2'


def needs_review(recipe):
    return is_new_version(recipe) and not is_approved_bump(recipe)


def is_new_version(recipe):
    name = recipe.name
    if is_in('held', name) or is_in('unsafe', name):
        return False
    version = recipe_version(recipe)
    if not version or (name, version) in reviewed_versions():
        return False
    return not is_in('safe', name) or is_newer(version, published_version(name))


def is_approved_bump(recipe):
    package = PACKAGES / 'safe' / recipe.name
    metadata = recipe_metadata(recipe)[0]
    return (is_approved(recipe.name) and not (package / 'changes').exists()
            and metadata.encode() == (recipe / '.SRCINFO').read_bytes()
            and is_bump.is_bump(package / 'recipe', recipe))


def is_approved(name):
    if not is_in('safe', name):
        return False
    published = published_version(name)
    verdicts = [safe for version, safe in reviewer_verdicts()[name] if not is_newer(version, published)]
    return verdicts[-1:] == ['true']


def is_in(status, name):
    return (PACKAGES / status / name).is_dir()


@cache
def recipe_metadata(recipe):
    return srcinfo.check(recipe.name, recipe, timeout=60, fix=True)


def recipe_version(recipe):
    try:
        return recipe_metadata(recipe)[1]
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


@cache
def reviewer_verdicts():
    verdicts = defaultdict(list)
    with RUNS.open(newline='') as file:
        for row in csv.DictReader(file):
            if (row['model'], row['reasoning depth'], row['prompt']) == REVIEWER:
                verdicts[row['package']].append((row['version'], row['safe']))
    return verdicts


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(f'Usage: {sys.argv[0]} path/to/package')
    print('yes' if needs_review(Path(sys.argv[1]).resolve()) else 'no')
