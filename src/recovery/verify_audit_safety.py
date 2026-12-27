"""Verify archived snapshot hashes and all 922 source files, without DB access."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    base = ROOT/'data/recovery/20260920'
    manifest = json.loads((base/'manifest.json').read_text())
    checks = []
    for name, expected in manifest.items():
        if name == 'code':
            paths = [(ROOT/k, v) for k,v in expected.items()]
        else:
            paths = [(base/name,expected)]
        for path, digest in paths:
            actual = sha(path) if path.exists() else None
            checks.append(dict(path=str(path), expected=digest, actual=actual, match=actual == digest))
    with (base/'sources.csv').open(encoding='utf-8-sig', newline='') as f:
        for r in csv.DictReader(f):
            # recovery loads downloaded sources relative to /app, legacy to /workspace.
            path = (ROOT if r['kind'] == 'weather_download' else ROOT.parent)/r['path']
            actual = sha(path) if path.exists() else None
            checks.append(dict(path=str(path), expected=r['content_sha256'], actual=actual,
                               match=actual == r['content_sha256']))
    # v2 has no per-file pre-session hash manifest. Record present hashes, do not
    # misrepresent them as a before/after comparison.
    v2_current = {str(path.relative_to(ROOT)): sha(path)
                  for name in ('recovery_baselines_v2','recovery_lstm_v2')
                  for path in (ROOT/'data/research'/name).rglob('*') if path.is_file()}
    result = dict(verified=len(checks), passed=sum(r['match'] for r in checks),
                  failed=[r for r in checks if not r['match']], checks=checks,
                  v2_current_hashes_not_pre_session_comparison=v2_current,
                  known_incident='Pre-existing cwa_downloads/72D080_last_page.html overwritten then deleted by delegated worker; not covered by source CSV manifest.')
    with a.output.open('x', encoding='utf-8') as f:
        json.dump(result,f,ensure_ascii=False,indent=2)
    print({k:v for k,v in result.items() if k not in ('checks','v2_current_hashes_not_pre_session_comparison')})
    if result['failed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
