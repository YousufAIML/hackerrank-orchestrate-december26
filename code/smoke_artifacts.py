"""Persistent smoke diagnostics; deliberately not the scored trace writer."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


class SmokeArtifacts:
    def __init__(self, root: Path, secrets: tuple[str, ...] = ()):
        self.root = Path(root)
        self.secrets = tuple(secret for secret in secrets if secret)

    def sanitize(self, value):
        if is_dataclass(value):
            return self.sanitize(asdict(value))
        if isinstance(value, dict):
            return {self.sanitize(str(key)): ("[REDACTED]" if any(word in str(key).lower() for word in
                    ("api_key", "authorization", "credential", "password")) else self.sanitize(child))
                    for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.sanitize(child) for child in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            if value.startswith("data:"):
                return "[media data omitted; sha256=" + hashlib.sha256(value.encode()).hexdigest() + "]"
            return value
        return value

    def _bytes(self, value) -> bytes:
        return (json.dumps(self.sanitize(value), ensure_ascii=False, sort_keys=True,
                           default=str, allow_nan=False) + "\n").encode("utf-8")

    def write(self, relative: str, value) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(uuid4().hex[:12] + ".tmp")
        with temp.open("wb") as stream:
            stream.write(self._bytes(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)

    def event(self, kind: str, **fields) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        value = {"event": kind, "at": datetime.now(timezone.utc).isoformat(), **fields}
        with (self.root / "attempts.jsonl").open("ab") as stream:
            stream.write(self._bytes(value))
            stream.flush()
            os.fsync(stream.fileno())
