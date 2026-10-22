"""Run journal, shared budgets and provider client. No orchestration framework."""
from __future__ import annotations
from urllib.parse import urlsplit
from dataclasses import asdict, dataclass, fields
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timezone
import json
import hashlib
import math
from pathlib import Path
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid

from finmas_config import ConfigError, Settings
from .net import classify_network_error, open_url

HTTP_SEMAPHORE = threading.BoundedSemaphore(4)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def cache_accounting(usage):
    names = ("prompt_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")
    result = {name: None for name in names}
    result.update(status="missing", cache_hit_fraction=None, issues=[])
    if not isinstance(usage, dict):
        return result
    for name in names:
        value = usage.get(name)
        if value is None:
            result["issues"].append("missing:" + name)
        elif type(value) is not int or value < 0:
            result["issues"].append("invalid:" + name)
        else:
            result[name] = value
    prompt, hit, miss = (result[name] for name in names[:3])
    inconsistent = prompt is not None and hit is not None and miss is not None and hit + miss != prompt
    if inconsistent:
        result["issues"].append("cache_split_does_not_equal_prompt_tokens")
    result["status"] = (
        "invalid" if any(x.startswith("invalid:") for x in result["issues"])
        else "inconsistent" if inconsistent else "incomplete" if result["issues"] else "complete"
    )
    if result["status"] in {"complete", "incomplete"} and hit is not None and miss is not None and hit + miss > 0:
        result["cache_hit_fraction"] = hit / (hit + miss)
    return result


class BudgetExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    model_calls: int = 10
    model_http_attempts: int = 12
    tool_calls: int = 18
    search_calls: int = 6
    read_calls: int = 8
    tool_http_attempts: int = 24
    output_tokens: int = 12000
    episode_seconds: float = 240
    tool_text_chars: int = 7000

    @classmethod
    def from_settings(cls, settings):
        raw = settings.runtime.get("limits", {})
        if not isinstance(raw, dict) or set(raw) - {f.name for f in fields(cls)}:
            raise ConfigError("runtime.limits contains unknown fields or is not a mapping")
        values = asdict(cls()) | raw
        for name, value in values.items():
            if type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
                raise ConfigError("runtime.limits." + name + " must be positive")
            if name != "episode_seconds" and type(value) is not int:
                raise ConfigError("runtime.limits." + name + " must be an integer")
        if values["model_calls"] < 2 or values["output_tokens"] < 1024:
            raise ConfigError("Use at least two model calls and 1024 output tokens")
        return cls(**values)


class Budget:
    def __init__(self, limits):
        self.limits = limits
        self.started = time.perf_counter()
        self.lock = threading.Lock()
        self.used = dict(model_calls=0, model_http_attempts=0, tool_calls=0,
                         search_calls=0, read_calls=0, tool_http_attempts=0, output_tokens=0)
        self.reserved_output = 0

    def remaining_seconds(self):
        remaining = self.limits.episode_seconds - (time.perf_counter() - self.started)
        if remaining <= 0:
            raise BudgetExceeded("episode_deadline")
        return remaining

    def take(self, name):
        with self.lock:
            self.remaining_seconds()
            if self.used[name] >= getattr(self.limits, name):
                raise BudgetExceeded(name)
            self.used[name] += 1

    def take_tool(self, name):
        with self.lock:
            self.remaining_seconds()
            counters = ["tool_calls"] + ({"search": ["search_calls"], "read": ["read_calls"]}.get(name, []))
            if any(self.used[key] >= getattr(self.limits, key) for key in counters):
                raise BudgetExceeded("tool_budget:" + name)
            for key in counters:
                self.used[key] += 1

    def reserve_model(self, desired, final=False):
        with self.lock:
            self.remaining_seconds()
            if self.used["model_calls"] >= self.limits.model_calls - (0 if final else 1):
                raise BudgetExceeded("model_calls_reserved_for_final")
            final_reserve = 0 if final else min(2048, self.limits.output_tokens // 3)
            available = self.limits.output_tokens - self.used["output_tokens"] - self.reserved_output - final_reserve
            cap = min(desired, available)
            if cap < 128:
                raise BudgetExceeded("output_tokens_reserved_for_final")
            self.reserved_output += cap
            self.used["model_calls"] += 1
            return cap

    def settle_output(self, reserved, actual):
        with self.lock:
            self.reserved_output -= reserved
            # Unknown provider usage consumes the reservation, never a fabricated zero.
            self.used["output_tokens"] += actual if type(actual) is int and actual >= 0 else reserved

    def snapshot(self):
        with self.lock:
            return {**self.used, "reserved_output_tokens": self.reserved_output,
                    "elapsed_seconds": round(time.perf_counter() - self.started, 4)}


class Journal:
    def __init__(self, root, settings, metadata, run_id=None):
        self.run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self.path = Path(root) / self.run_id
        self.path.mkdir(parents=True, exist_ok=False)
        self.settings = settings
        self.lock = threading.RLock()
        self.sequence = 0
        self.meta = {"run_id": self.run_id, "created_at": utc_now(), "state": "running", **metadata}
        self.write_json("run.json", self.meta)

    def write_json(self, name, value):
        with self.lock:
            destination = self.path / name
            temporary = destination.with_suffix(destination.suffix + ".tmp")
            temporary.write_text(json.dumps(self.settings.sanitize(value), ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            temporary.replace(destination)

    def event(self, kind, **data):
        with self.lock:
            self.sequence += 1
            value = self.settings.sanitize({"seq": self.sequence, "at": utc_now(), "kind": kind, **data})
            with (self.path / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
            return value

    def finish(self, **result):
        self.meta.update(result, finished_at=utc_now())
        self.write_json("run.json", self.meta)


# Standardized tariff for comparisons, not a claim about the user's invoice.
DEFAULT_PRICING = dict(input_cache_hit_per_million_usd=0.006,
                       input_cache_miss_per_million_usd=0.3,
                       output_per_million_usd=1.2, search_per_success_usd=0.00075,
                       fetch_per_success_usd=0.00075)


class ProviderError(RuntimeError):
    def __init__(self, state, message, status=None):
        super().__init__(message)
        self.state, self.status = state, status


class Client:
    def __init__(self, settings: Settings, budget: Budget, journal: Journal):
        self.settings, self.budget, self.journal = settings, budget, journal
        self.context = ssl.create_default_context(cafile=settings.ca_file)
        self.semaphore = HTTP_SEMAPHORE
        self.lock = threading.Lock()
        self.model_attempts = []
        self.web_success = {"search": 0, "fetch": 0}
        self.web_unknown_attempts = 0
        self.truncated_actors = set()
        self.final_finish_reasons = {}
        self.request_cache = {}
        self.request_inflight = {}
        self.request_reuse = {}
        self.pricing = {**DEFAULT_PRICING, **settings.pricing}
        for key in DEFAULT_PRICING:
            value = self.pricing[key]
            if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
                raise ConfigError("pricing." + key + " must be a nonnegative number")

    def request(self, url, payload=None, key=None, kind="public", actor="tools", retry=True):
        # Only successful evidence requests are reused, within this one run.
        # Model completions are never cached or replayed here.
        if kind == "model":
            return self._request(url, payload, key, kind, actor, retry)
        fingerprint = hashlib.sha256(json.dumps([kind, url, payload, key], sort_keys=True).encode()).hexdigest()
        with self.lock:
            cached = fingerprint in self.request_cache
            flight = self.request_inflight.get(fingerprint)
            owner = not cached and flight is None
            if owner:
                flight = Future()
                self.request_inflight[fingerprint] = flight
            elif cached:
                result = deepcopy(self.request_cache[fingerprint])
            if not owner:
                self.request_reuse[kind] = self.request_reuse.get(kind, 0) + 1
        if not owner:
            self.journal.event("http_reused", actor=actor, api_kind=kind, url=url,
                               reuse="completed" if cached else "in_flight")
            return result if cached else deepcopy(flight.result(timeout=self.budget.remaining_seconds()))
        try:
            result = self._request(url, payload, key, kind, actor, retry)
            with self.lock:
                self.request_cache[fingerprint] = deepcopy(result)
            flight.set_result(result)
            return result
        except BaseException as error:
            flight.set_exception(error)
            raise
        finally:
            with self.lock:
                self.request_inflight.pop(fingerprint, None)

    def _request(self, url, payload=None, key=None, kind="public", actor="tools", retry=True):
        attempts = 2 if retry else 1
        for attempt in range(1, attempts + 1):
            counter = "model_http_attempts" if kind == "model" else "tool_http_attempts"
            self.budget.take(counter)
            request_id = uuid.uuid4().hex[:12]
            started = time.perf_counter()
            self.journal.event("http_started", actor=actor, request_id=request_id, url=url,
                               api_kind=kind, attempt=attempt, payload=payload)
            record = dict(actor=actor, request_id=request_id, url=url, api_kind=kind, attempt=attempt)
            acquired = False
            data = None
            try:
                wait_started = time.perf_counter()
                acquired = self.semaphore.acquire(timeout=self.budget.remaining_seconds())
                if not acquired:
                    raise BudgetExceeded("http_semaphore_deadline")
                record["semaphore_wait_seconds"] = time.perf_counter() - wait_started
                timeout = min(self.settings.timeout_seconds, self.budget.remaining_seconds())
                if kind in {"public", "public_binary"}:
                    timeout = min(timeout, self.settings.network_options.get("public_timeout_seconds", 20))
                headers = {"User-Agent": "FinMAS/0.3 (research prototype)"}
                if key:
                    headers["Authorization"] = "Bearer " + key
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None, headers=headers)
                with open_url(req, timeout, self.context, self.settings.network_options) as response:
                    record.update(http_status=response.status, headers_seconds=time.perf_counter() - started,
                                  provider_request_id=response.headers.get("x-request-id") or response.headers.get("request-id"))
                    parts, size = [], 0
                    while True:
                        self.budget.remaining_seconds()
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        size += len(chunk)
                        limit = 16_000_000 if kind == "public_binary" and urlsplit(url).path.lower().endswith(".pdf") else 2_000_000
                        if size > limit:
                            raise ProviderError("response_too_large", f"Response exceeds {limit // 1_000_000} MB")
                        parts.append(chunk)
                    body = b"".join(parts)
                    charset = response.headers.get_content_charset() if hasattr(response.headers, "get_content_charset") else None
                    text = body.decode(charset or "utf-8", "replace")
                    if kind == "public_binary":
                        data = body
                    elif kind == "public":
                        data = text
                    else:
                        data = json.loads(text)
                        if not isinstance(data, dict):
                            raise ProviderError("invalid_payload", "Expected a JSON object")
                    record.update(state="ok", bytes=len(body))
            except urllib.error.HTTPError as error:
                record.update(state="http_error", http_status=error.code,
                              error=self.settings.redact(error.read(1600).decode("utf-8", "replace")))
            except (BudgetExceeded, ProviderError) as error:
                record.update(state=getattr(error, "state", "budget_exceeded"), error=str(error))
            except (json.JSONDecodeError, UnicodeError) as error:
                record.update(state="invalid_payload", error=str(error))
            except Exception as error:
                reason = getattr(error, "reason", error)
                record.update(state=classify_network_error(error), error=str(reason), error_type=type(reason).__name__)
            finally:
                if acquired:
                    self.semaphore.release()
                record["total_seconds"] = time.perf_counter() - started
                if kind == "model":
                    record["usage"] = data.get("usage") if isinstance(data, dict) else None
                    record["accounting"] = cache_accounting(record["usage"])
                    with self.lock:
                        self.model_attempts.append(record.copy())
                if kind in {"search", "fetch"}:
                    with self.lock:
                        if record.get("http_status") == 200:
                            self.web_success[kind] += 1
                        elif not record.get("http_status"):
                            self.web_unknown_attempts += 1
                recorded = {"binary": True, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} if isinstance(data, bytes) else data
                self.journal.event("http_finished", **record, response=recorded)
            if record["state"] == "ok":
                return data
            transient = record.get("http_status") in {408, 429, 500, 502, 503, 504} or record["state"] in {"timeout", "connection_reset"}
            if not transient or attempt == attempts:
                raise ProviderError(record["state"], self.settings.redact(record.get("error", "HTTP request failed")), record.get("http_status"))
            self.journal.event("retry", actor=actor, request_id=request_id, reason=record["state"])
            # Small bounded backoff; every retry consumes the shared HTTP budget.
            time.sleep(min(0.4 * attempt, max(0, self.budget.remaining_seconds() - 0.01)))
        raise AssertionError("unreachable")

    def chat(self, messages, tools=None, actor="single", final=False, output_cap=1000):
        if not self.settings.api_key:
            raise ConfigError("Model API key is missing; fill .env")
        cap = self.budget.reserve_model(min(output_cap, self.settings.params.get("max_tokens", 4096)), final)
        response = None
        try:
            body = {**self.settings.params, "model": self.settings.api_model, "messages": messages,
                    "max_tokens": cap, "stream": False}
            if tools:
                body.update(tools=tools, tool_choice="auto")
            # Do not replay a model request whose unknown completion could consume
            # the entire reserved output budget a second time.
            response = self.request(self.settings.base_url + "/chat/completions", body, self.settings.api_key, "model", actor, retry=False)
            try:
                choice = response["choices"][0]
                message = choice["message"]
                if message.get("role") != "assistant":
                    raise ValueError("Expected assistant message")
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise ProviderError("protocol_error", "Missing/invalid assistant choice") from error
            self.journal.event("model_message", actor=actor, returned_model=response.get("model"),
                               finish_reason=choice.get("finish_reason"), message=message)
            if final:
                with self.lock:
                    self.final_finish_reasons[actor] = choice.get("finish_reason")
            if choice.get("finish_reason") == "length":
                with self.lock:
                    self.truncated_actors.add(actor)
                self.journal.event("warning", actor=actor, error="model_output_truncated")
            return message
        finally:
            usage = cache_accounting(response.get("usage") if response else None)
            self.budget.settle_output(cap, usage["completion_tokens"])
            self.journal.write_json("live_metrics.json", self.metrics())

    def metrics(self):
        with self.lock:
            attempts, web_success = list(self.model_attempts), dict(self.web_success)
            request_reuse = dict(self.request_reuse)
        totals = {name: 0 for name in ("prompt_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens")}
        complete = 0
        valid_hits, valid_misses, cache_accounted = 0, 0, 0
        known_model_cost = 0.0
        no_cache_cost = 0.0
        by_actor = {}
        for attempt in attempts:
            account = attempt["accounting"]
            actor = by_actor.setdefault(attempt["actor"], {"http_attempts": 0, "known_prompt_tokens": 0,
                "known_completion_tokens": 0, "known_cache_hit_tokens": 0, "known_cache_miss_tokens": 0, "known_model_cost_usd": 0.0})
            actor["http_attempts"] += 1
            for name in totals:
                totals[name] += account[name] or 0
            actor["known_prompt_tokens"] += account["prompt_tokens"] or 0
            actor["known_completion_tokens"] += account["completion_tokens"] or 0
            actor["known_cache_hit_tokens"] += account["prompt_cache_hit_tokens"] or 0
            actor["known_cache_miss_tokens"] += account["prompt_cache_miss_tokens"] or 0
            if account["status"] in {"complete", "incomplete"} and account["prompt_cache_hit_tokens"] is not None and account["prompt_cache_miss_tokens"] is not None:
                valid_hits += account["prompt_cache_hit_tokens"]
                valid_misses += account["prompt_cache_miss_tokens"]
                cache_accounted += 1
            if account["status"] == "complete":
                complete += 1
                h, m, o = (account[k] for k in ("prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens"))
                cost = (h * self.pricing["input_cache_hit_per_million_usd"] + m * self.pricing["input_cache_miss_per_million_usd"] + o * self.pricing["output_per_million_usd"]) / 1e6
                known_model_cost += cost
                actor["known_model_cost_usd"] += cost
                no_cache_cost += ((h + m) * self.pricing["input_cache_miss_per_million_usd"] + o * self.pricing["output_per_million_usd"]) / 1e6
        tool_cost = sum(web_success[k] * self.pricing[k + "_per_success_usd"] for k in ("search", "fetch"))
        denominator = valid_hits + valid_misses
        all_known = complete == len(attempts) and self.web_unknown_attempts == 0
        return dict(known_token_totals=totals, model_http_attempts=len(attempts), usage_complete_attempts=complete,
                    usage_coverage=complete / len(attempts) if attempts else None,
                    known_cache_hit_fraction=valid_hits / denominator if denominator else None,
                    valid_cache_hit_tokens=valid_hits, valid_cache_miss_tokens=valid_misses,
                    cache_counter_coverage=cache_accounted / len(attempts) if attempts else None,
                    cost_usd=known_model_cost + tool_cost if all_known else None,
                    known_cost_usd=known_model_cost + tool_cost, known_model_cost_usd=known_model_cost,
                    search_fetch_cost_usd=tool_cost, successful_web_requests=web_success,
                    evidence_http_reuse=request_reuse,
                    web_requests_with_unknown_billing=self.web_unknown_attempts,
                    known_cost_without_model_cache_usd=no_cache_cost + tool_cost,
                    known_model_cache_savings_usd=no_cache_cost - known_model_cost,
                    pricing_basis="configured_standard_tariff_not_invoice", pricing=self.pricing, by_actor=by_actor,
                    budget=self.budget.snapshot())
