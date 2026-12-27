"""Seal this session's new audit artifacts and preserve uncommitted prerequisites.

Run once AFTER commits and git bundle creation. No source file is modified.
"""
import hashlib
import importlib.metadata
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/'data/recovery/session_handoff_20260922'
GIT=Path('/tmp/opencode/thesis-audit-20260922/.git')
DIRECTORIES=(
    'cwa_hourly_downloads','starred_hourly_audit_20260922',
    'starred_quality_scenarios_20260922','cwa_official_evidence_20260921',
    'cwa_frontend_evidence_20260922','observation_time_audit_20260922',
    'selection_design_audit_20260921','storage_dynamics_audit_20260922',
    'session_handoff_20260922',
)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    if not (OUT/'changes.bundle').is_file():
        raise FileNotFoundError('Create verified local git bundle first')
    # Keep the three pre-session untracked files out of our commits; preserve
    # required helper bytes separately so bundle+handoff remains reconstructible.
    dependencies=['src/recovery/cwa_quality_audit.py','tests/recovery/test_cwa_quality_audit.py']
    prereq=OUT/'prerequisites'
    prereq.mkdir(exist_ok=False)
    prerequisite_records=[]
    for name in dependencies:
        source=ROOT/name
        target=prereq/source.name
        with target.open('xb') as f:
            f.write(source.read_bytes())
        prerequisite_records.append(dict(original_path=name,archived_path=str(target.relative_to(ROOT)),sha256=sha(source)))
    commits=subprocess.check_output(['git',f'--git-dir={GIT}','log','--reverse','--format=%H %s','044264c..HEAD'],text=True)
    with (OUT/'local_commits.txt').open('x',encoding='utf-8') as f:
        f.write(commits)
    paths=[]
    for name in DIRECTORIES:
        directory=ROOT/'data/recovery'/name
        paths.extend(p for p in directory.rglob('*') if p.is_file())
    for directory in [ROOT/'src/recovery', ROOT/'tests/recovery']:
        paths.extend(directory.glob('*.py'))
    paths.extend(ROOT/'doc'/name for name in ('research_progress_20260921.md','research_progress_20260922.md','autonomous_research_session_20260922.md'))
    paths.extend([ROOT/'requirements-research.txt',ROOT/'requirements-audit.txt'])
    records={str(p.relative_to(ROOT)):dict(bytes=p.stat().st_size,sha256=sha(p)) for p in sorted(set(paths))}
    versions={name:importlib.metadata.version(name) for name in ('numpy','pandas','scipy','scikit-learn','joblib','psycopg','playwright','pypdf','pytest')}
    manifest=dict(created_utc=datetime.now(timezone.utc).isoformat(),base_commit='044264c',
                  branch='audit/autonomous-20260922',commits=commits.splitlines(),
                  dependencies=prerequisite_records,environment_versions=versions,files=records,
                  limitations=['Not a v3 dataset','Purposeful hourly pilot, not a population completeness estimate',
                               'Lost legacy 72D080_last_page.html is not restored by this package'])
    with (OUT/'artifact_manifest.json').open('x',encoding='utf-8') as f:
        json.dump(manifest,f,ensure_ascii=False,indent=2)
    # Independent second read catches write/capture errors while sealing.
    assert all(sha(ROOT/name)==r['sha256'] for name,r in records.items())
    print(json.dumps(dict(files_verified=len(records),commits=commits.splitlines(),versions=versions),ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
