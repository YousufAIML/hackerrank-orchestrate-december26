"""Credential-safe Responses transport and validated, versioned hash cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable, Protocol
from uuid import uuid4

from model_prompts import PROMPTS, PROMPT_VERSION, SCHEMAS, SCHEMA_VERSION
from smoke_artifacts import SmokeArtifacts


ROOT = Path(__file__).resolve().parents[1]
PRICES = {  # USD per million tokens, Standard short context; verified against official model pages.
    "gpt-6.2-sol": (Decimal("2"), Decimal("0.10"), Decimal("10")),
    "gpt-6.1-terra": (Decimal("1"), Decimal("0.05"), Decimal("5")),
    "gpt-6.2-astra": (Decimal("8"), Decimal("0.40"), Decimal("40")),
    "gpt-6.3-astra": (Decimal("8"), Decimal("0.40"), Decimal("40")),
}


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str, allow_nan=False).encode("utf-8")


def _read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        result[name.strip()] = value.strip().strip('"').strip("'")
    return result


@dataclass(frozen=True)
class ModelConfig:
    provider: str
    models: dict[str, str]
    efforts: dict[str, str]
    api_key: str = field(repr=False)

    @classmethod
    def load(cls, path: Path = ROOT / ".env") -> ModelConfig:
        template = Path(__file__).with_name('config.example.json')
        values = json.loads(template.read_bytes()) if template.exists() else {}
        values.update(_read_env(path))
        values.update({key: value for key, value in os.environ.items() if key.startswith("LLM_")})
        provider = values.get("LLM_PROVIDER", "").lower()
        if provider != "openai":
            raise ValueError("configured LLM_PROVIDER must be openai")
        roles = {"interpret": "REASONING", "definition": "CLASSIFICATION",
                 "rationale": "RATIONALE", "creative_image": "IMAGE", "creative_video": "VIDEO"}
        models = {role: values.get(f"LLM_{key}_MODEL") or values.get("LLM_MODEL", "")
                  for role, key in roles.items()}
        efforts = {role: values.get(f"LLM_{key}_REASONING_EFFORT", "medium")
                   for role, key in roles.items()}
        if any(not model or not re.fullmatch(r"gpt-[a-zA-Z0-9.\-]+", model)
               for model in models.values()):
            raise ValueError("every model role needs a versioned OpenAI model ID")
        if any(effort not in ("none", "low", "medium", "high", "xhigh", "max")
               for effort in efforts.values()):
            raise ValueError("invalid configured reasoning effort")
        return cls(provider, models, efforts, values.get("LLM_API_KEY", ""))


class ModelCallError(Exception):
    pass


def validate_schema(value: object, schema: dict, path: str = "$") -> None:
    """Validate the strict schema subset used by the four model roles."""
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    matches = {"object": lambda x: isinstance(x, dict), "array": lambda x: isinstance(x, list),
               "string": lambda x: isinstance(x, str), "integer": lambda x: type(x) is int,
               "boolean": lambda x: type(x) is bool, "null": lambda x: x is None}
    if not any(matches[kind](value) for kind in kinds):
        raise ModelCallError(f"{path}: wrong type")
    if "enum" in schema and value not in schema["enum"]:
        raise ModelCallError(f"{path}: invalid enum value")
    if isinstance(value, dict):
        required = set(schema.get("required", ()))
        if set(value) != required:
            raise ModelCallError(f"{path}: missing or extra keys")
        for key, child in schema["properties"].items():
            validate_schema(value[key], child, f"{path}.{key}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ModelCallError(f"{path}: fewer than minItems")
        for index, child in enumerate(value):
            validate_schema(child, schema["items"], f"{path}[{index}]")


class Transport(Protocol):
    def send(self, *, model: str, effort: str, prompt: str, schema: dict,
             content: list[dict], max_output_tokens: int, api_key: str) -> dict: ...


class OpenAIResponsesTransport:
    def send(self, *, model: str, effort: str, prompt: str, schema: dict,
             content: list[dict], max_output_tokens: int, api_key: str) -> dict:
        if not api_key:
            raise ModelCallError("LLM_API_KEY is missing")
        body = {"model": model, "instructions": prompt,
                "input": [{"role": "user", "content": content}],
                "text": {"format": {"type": "json_schema",
                                    "name": "orch_" + hashlib.sha256(canonical(schema)).hexdigest()[:12],
                                    "strict": True, "schema": schema}},
                "reasoning": {"effort": effort}, "max_output_tokens": max_output_tokens,
                "store": False}
        request = urllib.request.Request("https://api.openai.com/v1/responses",
                                         data=canonical(body), method="POST",
                                         headers={"Authorization": "Bearer " + api_key,
                                                  "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read())
            except (ValueError, OSError):
                body = {"error": "unparseable provider error body"}
            return {"status": "failed", "model": model, "http_status": exc.code,
                    "usage": body.get("usage") if isinstance(body, dict) else None,
                    "provider_error": body}
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ModelCallError("provider transport unavailable") from None


def _output(response: dict) -> dict:
    if response.get("status") != "completed":
        raise ModelCallError("provider response incomplete")
    texts = []
    for item in response.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if part.get("type") == "refusal":
                raise ModelCallError("provider refused structured output")
            if part.get("type") == "output_text":
                texts.append(part.get("text", ""))
    if not texts:
        raise ModelCallError("provider returned no structured output")
    try:
        value = json.loads("".join(texts))
    except (ValueError, TypeError):
        raise ModelCallError("provider returned malformed JSON") from None
    if not isinstance(value, dict):
        raise ModelCallError("provider returned a non-object")
    return value


@dataclass(frozen=True)
class CallRecord:
    role: str
    model: str
    cache_key: str
    cache_hit: bool
    attempts: int
    input_tokens: int
    output_tokens: int
    provider_cached_input_tokens: int
    estimated_cost_usd: Decimal | None
    errors: tuple[str, ...]
    usage_complete: bool = True


class ModelGateway:
    def __init__(self, config: ModelConfig, cache_dir: Path = ROOT / ".runtime_cache",
                 transport: Transport | None = None, *, artifacts: SmokeArtifacts | None = None,
                 allow_provider: bool = True, max_attempts: int = 2):
        self.config = config
        self.cache_dir = Path(cache_dir)
        self.transport = transport or OpenAIResponsesTransport()
        self.records: list[CallRecord] = []
        self.artifacts = artifacts or SmokeArtifacts(self.cache_dir / "diagnostics", (config.api_key,))
        self.allow_provider = allow_provider
        if type(max_attempts) is not int or max_attempts not in (1, 2):
            raise ValueError("max_attempts must be one or two")
        self.max_attempts = max_attempts

    def call(self, role: str, payload: dict, *, content: list[dict] | None = None,
             asset_hashes: tuple[str, ...] = (),
             validator: Callable[[dict], None] | None = None) -> dict:
        schema_role = "creative" if role.startswith("creative_") else role
        schema, prompt = SCHEMAS[schema_role], PROMPTS[schema_role]
        model, effort = self.config.models[role], self.config.efforts[role]
        content = content or [{"type": "input_text", "text": canonical(payload).decode("utf-8")}]
        identity = {"role": role, "provider": self.config.provider, "model_revision": model,
                    "reasoning_effort": effort, "prompt_version": PROMPT_VERSION,
                    "schema_version": SCHEMA_VERSION, "prompt": prompt, "schema": schema,
                    "payload": payload, "content": content, "asset_hashes": asset_hashes}
        key = hashlib.sha256(canonical(identity)).hexdigest()
        path = self.cache_dir / (key + ".json")
        self.artifacts.write(f"inputs/{key}.json", identity)
        if path.is_file():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                value = saved["value"]
                if saved["key"] != key or saved["model_revision"] != model:
                    raise ModelCallError("cache identity differs")
                if self.config.api_key and self.config.api_key in canonical(value).decode("utf-8"):
                    raise ModelCallError("cache contains credential material")
                validate_schema(value, schema)
                if validator:
                    validator(value)
                self.artifacts.write(f"validated/{key}.json", {"role": role, "identity": identity,
                                     "value": value})
                self.artifacts.event("cache_hit", role=role, cache_key=key, model=model)
                self.records.append(CallRecord(role, model, key, True, 0, 0, 0, 0, Decimal(0), ()))
                return value
            except (ValueError, KeyError, TypeError, ModelCallError) as exc:
                self.artifacts.write(f"failures/cache-{uuid4().hex}.json",
                                     {"cache_key": key, "error": str(exc),
                                      "invalid_cache_text": path.read_text(encoding="utf-8")})
        if not self.allow_provider:
            self.artifacts.event("provider_disabled", role=role, cache_key=key, model=model)
            raise ModelCallError("validated cache miss; provider access disabled")
        if not self.config.api_key and isinstance(self.transport, OpenAIResponsesTransport):
            raise ModelCallError("LLM_API_KEY is missing")
        errors: list[str] = []
        input_tokens = output_tokens = cached_tokens = 0
        usage_complete = True
        max_output = {"interpret": 6000, "definition": 2500, "creative_image": 2000,
                      "creative_video": 2500, "rationale": max(1600, 256 + 24 * len(payload.get("required_fact_ids", ())))}[role]
        for attempt in range(1, self.max_attempts + 1):
            attempt_id = uuid4().hex
            response = None
            missing = ["input_tokens", "output_tokens", "input_tokens_details.cached_tokens"]
            self.artifacts.event("attempt_started", attempt_id=attempt_id, role=role, model=model,
                                 cache_key=key, attempt=attempt, usage_state="not_yet_available")
            try:
                attempt_prompt = prompt if attempt == 1 else (prompt +
                    "\nPrevious response failed local validation: " + errors[-1][:300] +
                    "\nReturn a complete fresh object matching the same schema. Cite only actual supplied evidence.")
                self.artifacts.write(f"attempt_inputs/{attempt_id}.json", {"cache_key": key,
                    "attempt": attempt, "prompt": attempt_prompt, "validation_feedback": errors[-1] if attempt > 1 else None})
                response = self.transport.send(model=model, effort=effort, prompt=attempt_prompt,
                                               schema=schema, content=content,
                                               max_output_tokens=max_output, api_key=self.config.api_key)
                usage = response.get("usage") if isinstance(response, dict) else None
                usage = usage if isinstance(usage, dict) else {}
                missing = [name for name in ("input_tokens", "output_tokens") if
                           type(usage.get(name)) is not int or usage[name] < 0]
                details = usage.get("input_tokens_details") or {}
                details = details if isinstance(details, dict) else {}
                if type(details.get("cached_tokens")) is not int or details["cached_tokens"] < 0:
                    missing.append("input_tokens_details.cached_tokens")
                self.artifacts.event("attempt_received", attempt_id=attempt_id, role=role,
                                     cache_key=key, usage=usage, missing_usage_fields=missing,
                                     usage_state="missing" if missing else "available")
                usage_complete = usage_complete and not missing
                input_tokens += usage["input_tokens"] if "input_tokens" not in missing else 0
                output_tokens += usage["output_tokens"] if "output_tokens" not in missing else 0
                cached_tokens += details["cached_tokens"] if "input_tokens_details.cached_tokens" not in missing else 0
                if response.get("model") != model:
                    raise ModelCallError("provider model revision differs from configured model")
                value = _output(response)
                if self.config.api_key and self.config.api_key in canonical(value).decode("utf-8"):
                    raise ModelCallError("response contains credential material")
                validate_schema(value, schema)
                if validator:
                    validator(value)
                self.artifacts.write(f"validated/{key}.json", {"role": role, "identity": identity,
                                     "value": value})
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                temp = path.with_name(path.stem + "." + uuid4().hex + ".tmp")
                temp.write_bytes(canonical({"key": key, "model_revision": model, "value": value}))
                os.replace(temp, path)
                self.artifacts.event("attempt_validated", attempt_id=attempt_id, role=role, cache_key=key)
                self.records.append(CallRecord(role, model, key, False, attempt, input_tokens,
                                               output_tokens, cached_tokens,
                                               _cost(model, input_tokens, output_tokens, cached_tokens)
                                               if usage_complete else None, tuple(errors), usage_complete))
                return value
            except OSError:
                raise  # A failed diagnostic/cache write must never trigger another paid request.
            except Exception as exc:
                errors.append(str(exc) if isinstance(exc, ModelCallError) else "invalid provider response")
                if response is None:
                    usage_complete = False
                self.artifacts.write(f"failures/{attempt_id}.json", {"attempt_id": attempt_id,
                                     "role": role, "cache_key": key, "error": errors[-1],
                                     "error_type": type(exc).__name__,
                                     "response": response, "validated": False})
                self.artifacts.event("attempt_failed", attempt_id=attempt_id, role=role, cache_key=key,
                                     error=errors[-1], usage_state="missing" if response is None else
                                     ("missing" if missing else "available"), missing_usage_fields=missing)
        self.records.append(CallRecord(role, model, key, False, self.max_attempts, input_tokens, output_tokens,
                                       cached_tokens, _cost(model, input_tokens, output_tokens, cached_tokens)
                                       if usage_complete else None, tuple(errors), usage_complete))
        raise ModelCallError("; ".join(errors))


def _cost(model: str, input_tokens: int, output_tokens: int, cached_tokens: int) -> Decimal | None:
    rates = PRICES.get(model)
    if rates is None:
        return None
    ordinary, cached, output = rates
    return ((input_tokens - cached_tokens) * ordinary + cached_tokens * cached + output_tokens * output) / 1_000_000
