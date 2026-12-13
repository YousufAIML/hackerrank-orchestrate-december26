"""Reject local credential files in submission ZIPs, including nested ZIPs."""

from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[2]
SUBMISSION_ARCHIVES = ("code.zip", "chat_transcript.zip", "agent-trace.zip")


def env_entries(data: bytes, archive_name: str) -> list[str]:
    issues: list[str] = []
    with ZipFile(BytesIO(data)) as archive:
        for member in archive.infolist():
            if member.is_dir():
                continue
            parts = member.filename.replace("\\", "/").split("/")
            if any(part == ".env" or part.startswith(".env.") for part in parts):
                issues.append(f"{archive_name}:{member.filename}")
            elif member.filename.lower().endswith(".zip"):
                issues.extend(env_entries(archive.read(member), f"{archive_name}:{member.filename}"))
    return issues


def check_archives(root: Path = ROOT) -> list[str]:
    issues: list[str] = []
    for name in SUBMISSION_ARCHIVES:
        path = root / name
        if path.exists():
            try:
                issues.extend(env_entries(path.read_bytes(), name))
            except BadZipFile:
                issues.append(f"{name}: invalid ZIP")
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    issues = check_archives(args.root)
    if issues:
        for issue in issues:
            print("Rejected credential file in archive:", issue)
        return 1
    print("Submission archives contain no .env entries (existing archives checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
