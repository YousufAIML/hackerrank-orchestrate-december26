"""Bounded, restartable production run; assembles only API-generated CSV records."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from data import DatasetReader, read_requests
from main import run
from model import ModelConfig, canonical
from reporting import HEADER
from usage import markdown_usage, summarize_attempts


def reusable(directory, request, models):
    path = directory / 'traces' / (request.case_id + '.json')
    if not path.exists():
        return False
    trace = json.loads(path.read_bytes())
    with DatasetReader() as reader:
        brief_hash = reader.load_case(request).brief.sha256
    return (trace.get('state') == 'finalized'
            and trace.get('request_sha256') == hashlib.sha256(canonical(asdict(request))).hexdigest()
            and trace.get('brief_sha256') == brief_hash
            and trace.get('csv_row_sha256') == hashlib.sha256(trace.get('row', '').encode()).hexdigest()
            and (directory / 'models.json').exists()
            and json.loads((directory / 'models.json').read_bytes()) == models)


def run_full(requests_path, output_path, run_dir, *, workers=6, cache_only=False, max_attempts=2):
    if not 1 <= workers <= 12:
        raise ValueError('workers must be between 1 and 12')
    requests = read_requests(Path(requests_path))
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    config = ModelConfig.load()
    models = {'models': config.models, 'efforts': config.efforts}
    # A source digest prevents resuming a finalized row after implementation changes.
    models['source_sha256'] = hashlib.sha256(b''.join(
        p.name.encode() + p.read_bytes() for p in sorted(Path(__file__).parent.glob('*.py')))).hexdigest()
    header = (','.join(HEADER) + '\n').encode()

    def execute(request):
        case_dir = directory / 'cases' / request.case_id
        case_dir.mkdir(parents=True, exist_ok=True)
        if reusable(case_dir, request, models):
            return request.case_id, 'resumed'
        request_path = case_dir / 'request.csv'
        with request_path.open('w', encoding='utf-8', newline='') as stream:
            fields = [key for key in asdict(request) if key != 'source']
            writer = csv.DictWriter(stream, fields, lineterminator='\n')
            writer.writeheader()
            writer.writerow({k: '' if v is None else str(v) for k, v in asdict(request).items() if k != 'source'})
        run(request_path, case_dir / 'output.csv', case_dir, cache_only=cache_only,
            max_attempts=max_attempts, cache_dir=directory / 'cache', requests_override=(request,))
        (case_dir / 'models.json').write_bytes(canonical(models) + b'\n')
        return request.case_id, 'completed'

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(execute, request): request.case_id for request in requests}
        for ordinal, future in enumerate(as_completed(futures), 1):
            case_id, state = future.result()
            print(f'{ordinal}/{len(requests)} {case_id} {state}', flush=True)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix('.tmp')
    trace_dir = directory / 'traces'
    trace_dir.mkdir(exist_ok=True)
    events = []
    with temp.open('wb') as stream:
        stream.write(header)
        for ordinal, request in enumerate(requests, 1):
            case_dir = directory / 'cases' / request.case_id
            trace = json.loads((case_dir / 'traces' / (request.case_id + '.json')).read_bytes())
            record = trace['row'].encode('utf-8')
            assert hashlib.sha256(record).hexdigest() == trace['csv_row_sha256']
            stream.write(record)
            trace['row_number'] = ordinal
            (trace_dir / (request.case_id + '.json')).write_bytes(canonical(trace) + b'\n')
            journal = case_dir / 'diagnostics/attempts.jsonl'
            if journal.exists():
                events.extend(journal.read_text(encoding='utf-8').splitlines())
    os.replace(temp, output)
    journal = directory / 'attempts.jsonl'
    journal.write_text('\n'.join(events) + ('\n' if events else ''), encoding='utf-8', newline='\n')
    usage = summarize_attempts(journal, len(requests))
    (directory / 'usage.json').write_bytes(canonical(usage) + b'\n')
    (directory / 'usage_report.md').write_text(markdown_usage(usage, len(requests)), encoding='utf-8', newline='\n')
    return usage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--requests', type=Path, default=Path('dataset/marketing_requests.csv'))
    parser.add_argument('--output', type=Path, default=Path('output.csv'))
    parser.add_argument('--run-dir', type=Path, default=Path('.runs/final'))
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--cache-only', action='store_true')
    parser.add_argument('--max-attempts', type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    run_full(args.requests, args.output, args.run_dir, workers=args.workers,
             cache_only=args.cache_only, max_attempts=args.max_attempts)


if __name__ == '__main__':
    main()
