import csv
import json
import sys
import tomllib
from collections import defaultdict
from functools import cache
from pathlib import Path

if __package__:
    from . import needs_review, source_pins, srcinfo
else:
    import needs_review
    import source_pins
    import srcinfo

AUTOMATIC_SCORES = (1, 2)


def needs_human(recipe, review):
    name = recipe.name
    return (review['safe'] is not True
            or review['danger_score'] not in AUTOMATIC_SCORES
            or needs_review.is_in('held', name)
            or needs_review.is_in('unsafe', name)
            or has_protected_review(name)
            or score_jumped(name, review)
            or adds_unpinned_source(recipe))


def has_protected_review(name):
    published = published_review(name)
    reviewers = ' '.join(published.get('reviewed_by', [])).lower()
    return bool(published.get('findings')) or 'mythos' in reviewers or 'maintainer' in reviewers


def score_jumped(name, review):
    published = published_review(name)
    same_reviewer = any((run['model'], run['reasoning depth'], run['prompt'])
                        == (review['model'], review['effort'], review['prompt']) for run in past_runs()[name])
    return bool(published) and same_reviewer and abs(review['danger_score'] - published['score']) >= 2


def adds_unpinned_source(recipe):
    name = recipe.name
    metadata, _ = srcinfo.check(name, recipe, timeout=60, fix=True)
    sources = unpinned_sources(name, metadata, recipe)
    if needs_review.is_in('safe', name):
        published = needs_review.PACKAGES / 'safe' / name / 'recipe'
        sources -= unpinned_sources(name, needs_review.published_metadata(name), published)
    return bool(sources)


def unpinned_sources(name, metadata, recipe):
    status, urls = source_pins.status(name, metadata, (recipe / 'PKGBUILD').read_text(errors='replace'))
    if status == 'git':
        return set()
    if status == 'mismatch':
        return {status}
    pkgver = srcinfo.parse_srcinfo(metadata)[0]['pkgver'][0]
    return {url.replace(pkgver, '$pkgver') for url in urls}


def published_review(name):
    path = needs_review.PACKAGES / 'safe' / name / 'review.toml'
    return tomllib.loads(path.read_text()) if path.is_file() else {}


@cache
def past_runs():
    runs = defaultdict(list)
    with needs_review.RUNS.open(newline='') as file:
        for run in csv.DictReader(file):
            runs[run['package']].append(run)
    return runs


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(f'Usage: {sys.argv[0]} path/to/package path/to/review.json')
    review = json.loads(Path(sys.argv[2]).read_text())
    print('yes' if needs_human(Path(sys.argv[1]).resolve(), review) else 'no')
