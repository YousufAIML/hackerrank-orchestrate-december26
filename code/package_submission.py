"""Create clean submission archives with allowlisted sources and sanitized traces."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from model import ROOT, _read_env


def sanitize(text, secrets):
    for value in secrets:
        if value:
            text = text.replace(value, '[REDACTED]')
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{16,}', '[REDACTED_API_KEY]', text)
    home = str(Path.home())
    for prefix in (home.replace('\\', '\\\\'), home, Path.home().as_posix()):
        text = text.replace(prefix, '%USERPROFILE%')
    return text


def write_zip(path, members, secrets):
    with ZipFile(path, 'w', ZIP_DEFLATED, compresslevel=7) as archive:
        for name, data in members:
            if any(part.startswith('.env') for part in name.split('/')):
                raise ValueError('credential file cannot be archived')
            if any(secret.encode() in data for secret in secrets if secret):
                raise ValueError('credential material detected; archive blocked')
            archive.writestr(name, data)
    with ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError('archive integrity check failed')


def package(run_dir, *, sessions_closed=False, transcript_only=False, code_only=False):
    if transcript_only and code_only:
        raise ValueError('transcript_only and code_only are mutually exclusive')
    directory = Path(run_dir)
    values = _read_env(ROOT / '.env')
    secrets = [value for key, value in values.items() if any(word in key for word in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'))]
    if not transcript_only:
        members = []
        for source in sorted((ROOT / 'code').glob('*.py')):
            if source.name != 'profile_dataset.py':
                members.append(('code/' + source.name, source.read_bytes()))
        for name in ('main.py', 'output_validator.py', 'sample_scorer.py', 'check_submission_archives.py'):
            members.append(('code/evaluation/' + name, (ROOT / 'code/evaluation' / name).read_bytes()))
        for name in ('evaluation.md', 'usage_report.md', 'usage.json'):
            members.append(('evaluation/' + name, (directory / name).read_bytes()))
        for source in sorted((directory / 'traces').glob('*.json')):
            members.append(('evaluation/traces/' + source.name, source.read_bytes()))
        generation = directory.parent / 'final-generation'
        if generation.exists():
            for source in sorted((generation / 'traces').glob('*.json')):
                members.append(('evaluation/generation_traces/' + source.name, source.read_bytes()))
            members.append(('evaluation/provider_attempts.jsonl', (generation / 'attempts.jsonl').read_bytes()))
        for name, source in (('README.md', ROOT / 'code/SUBMISSION_README.md'),
                             ('requirements.txt', ROOT / 'code/requirements.txt'),
                             ('code/config.example.json', ROOT / 'code/config.example.json'),
                             ('ARCHITECTURE.md', ROOT / 'ARCHITECTURE.md')):
            members.append((name, source.read_bytes()))
        write_zip(ROOT / 'code.zip', members, secrets)
    if code_only:
        path = ROOT / 'code.zip'
        print('code.zip', path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
        return
    # Export only sessions belonging to this checkout. An active snapshot is explicitly marked.
    session_root = Path.home() / '.codex/sessions'
    exports = []
    for source in sorted(session_root.rglob('rollout-*.jsonl')):
        with source.open(encoding='utf-8') as stream:
            first = stream.readline()
        if ROOT.name not in first:
            continue
        lines = source.read_text(encoding='utf-8').splitlines()
        clean = []
        for line in lines:
            try:
                json.loads(line)
            except ValueError:
                continue  # A partial final write is excluded and disclosed in the snapshot note.
            clean.append(sanitize(line, secrets))
        exports.append(('agent-trace/codex/' + source.name, ('\n'.join(clean) + '\n').encode()))
    note = ('Coding sessions confirmed closed by the caller.\n' if sessions_closed else
            'PROVISIONAL: the current coding session was active when exported. After ending it, rerun '
            'python -B code/package_submission.py --run-dir .runs/final --transcript-only --sessions-closed\n')
    exports.append(('agent-trace/EXPORT_STATUS.txt', (note +
        'Only matching checkout session files are included. Credential patterns are redacted; '
        'authentication/configuration files are excluded.\n').encode()))
    write_zip(ROOT / 'agent-trace.zip', exports, secrets)
    log = sanitize((ROOT / 'log.txt').read_text(encoding='utf-8'), secrets).encode()
    write_zip(ROOT / 'chat_transcript.zip', [('log.txt', log), ('agent-trace.zip', (ROOT / 'agent-trace.zip').read_bytes())], secrets)
    for name in ('code.zip', 'output.csv', 'chat_transcript.zip'):
        path = ROOT / name
        print(name, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
    print(note.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, default=Path('.runs/final'))
    parser.add_argument('--sessions-closed', action='store_true')
    parser.add_argument('--transcript-only', action='store_true')
    parser.add_argument('--code-only', action='store_true')
    args = parser.parse_args()
    package(args.run_dir, sessions_closed=args.sessions_closed, transcript_only=args.transcript_only, code_only=args.code_only)


if __name__ == '__main__':
    main()
