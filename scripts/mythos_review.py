import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__:
    from . import srcinfo
else:
    import srcinfo

ROOT = Path(__file__).resolve().parents[1]
STAGE = Path('/var/tmp/vr')
MODEL = 'claude-mythos-5-2'
HELPER = 'claude-haiku-5-5'
EFFORT = 'xhigh'
CAP = 10
RATES = dict(input=8.0, output=40.0, cache_read=0.20, write_5m=10.0, write_1h=16.0)
LABEL = sys.argv[4] if len(sys.argv) > 4 else 'prompt-1'
SCHEMA = dict(type='object',
              properties=dict(danger_score=dict(type='integer'), safe=dict(type='boolean'),
                              explanation=dict(type='string')),
              required=['danger_score', 'safe', 'explanation'], additionalProperties=False)
lock = threading.Lock()


def sandbox(package):
    hidden = [str(Path.home()), '/tmp', '/run/user', '/mnt', '/media', '/root']
    return dict(permissions=dict(deny=['Read(//home/**)', 'Read(//tmp/**)', 'Read(//run/**)']),
                sandbox=dict(enabled=True, failIfUnavailable=True, allowUnsandboxedCommands=False,
                             filesystem=dict(denyWrite=[str(package), '/tmp'], denyRead=hidden),
                             network=dict(allowedDomains=['*'])))


def plan_usage():
    out = subprocess.run(['claude', '-p', '/usage', '--output-format', 'stream-json', '--verbose',
                          '--no-session-persistence'], capture_output=True, text=True, timeout=120).stdout
    for line in out.splitlines():
        row = json.loads(line)
        if row.get('type') == 'assistant' and row.get('usage_report'):
            report = row['usage_report']
            limits = {}
            for limit in report['rate_limits']['limits']:
                scope = ((limit.get('scope') or {}).get('model') or {}).get('display_name')
                limits[limit['kind'] + (':' + scope if scope else '')] = dict(
                    percent=limit['percent'], resets_at=limit['resets_at'])
            return dict(time=time.time(), limits=limits, extra_usage=report.get('extra_usage'))
    raise RuntimeError('no usage report')


def log_usage(run, purpose):
    reading = dict(purpose=purpose, **plan_usage())
    with lock, (run / 'usage.jsonl').open('a') as f:
        f.write(json.dumps(reading) + '\n')
    return reading


def tokens(result):
    usage = result['modelUsage'][MODEL]
    return dict(requests=result.get('num_turns', 0), input=usage['inputTokens'], output=usage['outputTokens'],
                thinking=usage.get('thinkingTokens', 0), cache_read=usage['cacheReadInputTokens'],
                write_5m=usage['cacheCreationEphemeral5mInputTokens'],
                write_1h=usage['cacheCreationEphemeral1hInputTokens'])


def actions(rows):
    failed = {block.get('tool_use_id'): bool(block.get('is_error')) for row in rows if row.get('type') == 'user'
              and isinstance(row['message'].get('content'), list)
              for block in row['message']['content'] if block.get('type') == 'tool_result'}
    log = []
    for row in rows:
        if row.get('type') != 'assistant':
            continue
        for block in row['message'].get('content', []):
            if block.get('type') != 'tool_use' or block['name'] == 'StructuredOutput':
                continue
            given = block.get('input') or {}
            detail = given.get('command') or given.get('url') or given.get('query') or given.get('file_path') \
                or given.get('pattern') or ''
            log.append(dict(tool=block['name'], detail=detail, failed=failed.get(block['id'])))
    return log


def review(run, prompt, name):
    home = STAGE / hashlib.sha256((run.name + '/' + name).encode()).hexdigest()[:10]
    package = home / 'package'
    scratch = home / 'scratch'
    shutil.rmtree(home, ignore_errors=True)
    source = next(p for p in [run / 'pkgbuilds' / name, *(ROOT / 'packages' / group / name / 'recipe'
                                                           for group in ('unsafe', 'safe'))] if p.is_dir())
    changed = source.parent / 'changes' / '.SRCINFO'
    regenerated = (source.parent / 'review.toml').is_file() and changed.is_file()
    metadata = changed if regenerated else source / '.SRCINFO'
    base, _ = srcinfo.parse_srcinfo(metadata.read_text(errors='replace'))
    version = srcinfo.version(base)
    if version is None:
        raise ValueError('missing or ambiguous .SRCINFO version')
    shutil.copytree(source, package, symlinks=True)
    if regenerated:
        (package / '.SRCINFO').write_bytes(changed.read_bytes())
    (scratch / 'tmp').mkdir(parents=True)
    clean = dict(PATH=os.environ['PATH'], HOME=str(Path.home()), LANG='C.UTF-8', TMPDIR=str(scratch / 'tmp'))
    command = ['claude', '-p', '--safe-mode', '--strict-mcp-config',
               '--tools', 'Read,Glob,Grep,WebFetch,WebSearch,Bash', '--allowedTools', 'Bash,WebFetch,WebSearch',
               '--add-dir', str(package), '--settings', json.dumps(sandbox(package)),
               '--model', MODEL, '--effort', EFFORT, '--system-prompt', prompt,
               '--json-schema', json.dumps(SCHEMA), '--permission-mode', 'dontAsk',
               '--output-format', 'stream-json', '--verbose']
    follow = run / 'followup' / (name + '.txt')
    session = str(uuid.uuid4())
    keep = ['--session-id', session] if follow.is_file() else ['--no-session-persistence']
    extra = run / 'extra' / (name + '.json')
    given = json.loads(extra.read_text()) if extra.is_file() else {}
    message = json.dumps(dict(package=name, directory=str(package), scratch=str(scratch), **given))
    started = time.time()
    try:
        done = subprocess.run(command + keep, input=message, capture_output=True, text=True, timeout=2700,
                              cwd=scratch, env=clean)
        again = subprocess.run(command + ['--resume', session], input=follow.read_text(), capture_output=True,
                               text=True, timeout=2700, cwd=scratch, env=clean) if follow.is_file() else None
    finally:
        shutil.rmtree(home, ignore_errors=True)
    (run / 'raw' / (name + '.jsonl')).write_text(done.stdout)
    rows = [json.loads(line) for line in done.stdout.splitlines() if line.startswith('{')]
    if 'Sandbox is required but failed to initialize' in done.stdout:
        raise RuntimeError('sandbox failed to initialize')
    result = next(row for row in reversed(rows) if row.get('type') == 'result')
    if result.get('is_error') or result.get('subtype') != 'success':
        raise RuntimeError(str(result.get('subtype')) + ': ' + str(result.get('result'))[:300])
    verdict = result['structured_output']
    assert type(verdict['safe']) is bool and 1 <= verdict['danger_score'] <= 10
    models = sorted(result.get('modelUsage') or {})
    assert MODEL in models and set(models) <= {MODEL, HELPER}, models
    init = next(row for row in rows if row.get('type') == 'system' and row.get('subtype') == 'init')
    usage = tokens(result)
    windows = [row['rate_limit_info'].get('unifiedWindows') for row in rows if row.get('type') == 'rate_limit_event']
    explanation = verdict['explanation'].replace(str(package) + '/', '').replace(str(scratch) + '/', '')
    record = dict(package=name, version=version, model=MODEL, effort=EFFORT, prompt=LABEL, extra=given,
                  danger_score=verdict['danger_score'], safe=verdict['safe'], explanation=explanation,
                  usage=usage, usd_equivalent=round(sum(usage[key] * RATES[key] for key in RATES) / 1e6, 6),
                  harness_cost_usd=result.get('total_cost_usd'), seconds=round(time.time() - started, 1),
                  plan_windows=windows[-1] if windows else None, actions=actions(rows),
                  tools_available=init.get('tools'), claude_code=init.get('claude_code_version'), models=models)
    if again:
        (run / 'raw' / (name + '.followup.jsonl')).write_text(again.stdout)
        later = next(json.loads(line) for line in reversed(again.stdout.splitlines())
                     if line.startswith('{') and json.loads(line).get('type') == 'result')
        record['followup'] = dict(message=follow.read_text(), verdict=later.get('structured_output'),
                                  result=later.get('result'), usage=tokens(later),
                                  harness_cost_usd=later.get('total_cost_usd'))
    (run / 'responses' / (name + '.json')).write_text(json.dumps(record, indent=1) + '\n')
    return record


def main(run_name, names, concurrency):
    run = ROOT / 'local/runs' / run_name
    for sub in ('responses', 'raw'):
        (run / sub).mkdir(parents=True, exist_ok=True)
    prompt = (ROOT / 'prompts' / (LABEL + '.md')).read_text()
    pending = [n for n in names if not (run / 'responses' / (n + '.json')).exists()]
    print('pending', len(pending), 'of', len(names), flush=True)
    print('before', json.dumps(log_usage(run, 'before')['limits']), flush=True)
    counter = dict(done=0, failed=0)
    halt = threading.Event()

    def work(name):
        if halt.is_set():
            return
        for attempt in (1, 2):
            try:
                record = review(run, prompt, name)
                break
            except Exception as error:
                with lock, (run / 'errors.jsonl').open('a') as f:
                    f.write(json.dumps(dict(time=time.time(), package=name, attempt=attempt,
                                            error=str(error)[:500])) + '\n')
                record = None
        with lock:
            counter['done' if record else 'failed'] += 1
            finished = counter['done'] + counter['failed']
        print(finished, name, record and record['danger_score'], record and round(record['harness_cost_usd'], 2),
              flush=True)
        if finished % 10 == 0:
            session = log_usage(run, 'after ' + str(finished))['limits'].get('session', {}).get('percent', 0)
            print('session percent', session, flush=True)
            if session >= 95:
                halt.set()

    with ThreadPoolExecutor(min(CAP, concurrency)) as pool:
        list(pool.map(work, pending))
    print('after', json.dumps(log_usage(run, 'after')['limits']), flush=True)

    records = [json.loads(p.read_text()) for p in sorted((run / 'responses').glob('*.json'))]
    with (run / 'verdicts.csv').open('w', newline='') as f:
        writer = csv.writer(f, lineterminator='\n')
        writer.writerow(['package', 'version', 'danger score', 'model', 'reasoning depth', 'prompt', 'safe'])
        for r in records:
            if not r.get('version'):
                print('Skipping verdict without a recorded version:', r['package'], file=sys.stderr)
                continue
            writer.writerow([r['package'], r['version'], r['danger_score'], MODEL, EFFORT, LABEL, str(r['safe']).lower()])
    total = dict(requests=0, input=0, output=0, thinking=0, cache_read=0, write_5m=0, write_1h=0)
    for r in records:
        for key in total:
            total[key] += r['usage'][key]
    scores = {}
    for r in records:
        scores[r['danger_score']] = scores.get(r['danger_score'], 0) + 1
    summary = dict(completed=len(records), target=len(names), failed=counter['failed'], halted=halt.is_set(),
                   model=MODEL, effort=EFFORT, prompt=LABEL, concurrency=min(CAP, concurrency), usage=total,
                   usd_equivalent=round(sum(r['usd_equivalent'] for r in records), 2),
                   harness_cost_usd=round(sum(r['harness_cost_usd'] or 0 for r in records), 2),
                   scores=dict(sorted(scores.items())),
                   safe=dict(true=sum(r['safe'] for r in records), false=sum(not r['safe'] for r in records)))
    (run / 'summary.json').write_text(json.dumps(summary, indent=1) + '\n')
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    main(sys.argv[1], Path(sys.argv[2]).read_text().split(), int(sys.argv[3]))
