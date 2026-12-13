"""Frozen, bounded Phase 4 diagnostic pilot. Never reads worked answers."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from data import DATASET, DatasetReader, read_requests
from citations import request_payload
from model import ModelConfig, canonical
from smoke_phase4 import ROOT, run_smoke


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--cache-only", action="store_true")
    parser.add_argument("--case-id", action="append", help="Affected subset of the frozen manifest")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_bytes())
    requests = {r.case_id: r for r in (*read_requests(DATASET / "sample_marketing_requests.csv"), *read_requests())}
    chosen = []
    for entry in manifest["requests"]:
        request = requests[entry["case_id"]]
        if hashlib.sha256(canonical(request_payload(request))).hexdigest() != entry["request_sha256"]:
            raise ValueError("frozen request changed")
        chosen.append(request)
    if len(chosen) != 10 or len({r.case_id for r in chosen}) != 10:
        raise ValueError("pilot must contain ten distinct preselected requests")
    selected_ids = set(args.case_id or (r.case_id for r in chosen))
    if not selected_ids <= {r.case_id for r in chosen}:
        raise ValueError("qualification subset must belong to the frozen manifest")
    if not args.run_dir.resolve().is_relative_to((ROOT / ".smoke_runs").resolve()):
        raise ValueError("diagnostics must remain in the ignored smoke directory")
    with DatasetReader() as reader:
        for entry, request in zip(manifest["requests"], chosen):
            if reader.load_case(request).brief.sha256 != entry["brief_sha256"]:
                raise ValueError("frozen brief changed")
        result = run_smoke([r for r in chosen if r.case_id in selected_ids], reader, ModelConfig.load(), args.run_dir,
                           cache_only=args.cache_only, max_attempts=1)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
