"""Plan first, reserve bounded execution slots, then use the existing Blackboard writer."""
from dataclasses import replace
from hashlib import sha256
import json
import threading
import time
from contextlib import nullcontext

from .coordinator import Coordinator, ScopedTools
from .market_analysis import market_results
from .tools import tool_schema

EXTENDED_LIMITS = dict(model_calls=18, model_http_attempts=22, tool_calls=32,
                       search_calls=12, read_calls=14, tool_http_attempts=42,
                       output_tokens=24000, episode_seconds=420, tool_text_chars=7000)
_PLAN_LOCKS = [threading.Lock() for _ in range(257)]


def extended_settings(settings):
    return replace(settings, runtime={**settings.runtime, "limits": dict(EXTENDED_LIMITS)})


# A dated cross-asset comparison can own both endpoints per series, dates
# and derived returns. This bounds metadata only, not the number of calls.
PLANNED_FACT_KEYS = 12


def plan_schema(roles, max_jobs):
    text = {"type": "string"}
    fields = dict(task_id=text, role={"type": "string", "enum": roles}, goal=text,
                  owns={"type": "array", "items": text, "minItems": 1, "maxItems": PLANNED_FACT_KEYS},
                  depends_on={"type": "array", "items": text},
                  max_calls={"type": "integer", "minimum": 1, "maximum": 4})
    jobs = {"type": "array", "maxItems": max_jobs, "items": {
        "type": "object", "properties": fields, "required": list(fields),
        "additionalProperties": False}}
    return tool_schema("submit_plan", "Schedule one complete acyclic investigation with explicit inputs.",
                       {"jobs": jobs}, ["jobs"])


def allocate(requests, capacity):
    """Max-min fair allocation in plan order. Never silently drop a parent."""
    if capacity < len(requests):
        raise ValueError("Not enough capacity for every planned job")
    quotas = [0] * len(requests)
    for level in range(max(requests, default=0)):
        for i, want in enumerate(requests):
            if want > level and capacity > 0:
                quotas[i] += 1
                capacity -= 1
    return quotas


def parse_jobs(message):
    calls = message.get("tool_calls") or []
    if calls:
        if len(calls) != 1 or calls[0]["function"]["name"] != "submit_plan":
            raise ValueError("Expected one submit_plan call")
        response = json.loads(calls[0]["function"]["arguments"])
    else:
        raw = (message.get("content") or "").strip()
        if raw.startswith("```"):
            raw = raw[3:].removeprefix("json").removesuffix("```").strip()
        response = json.loads(raw)
    if not isinstance(response, dict) or not isinstance(response.get("jobs"), list):
        raise ValueError("Invalid plan envelope")
    return response["jobs"]


class PlannedTools(ScopedTools):
    """Public sources can be rediscovered. Other workers' opaque S-ids are private."""
    def __init__(self, tools, job, visible):
        super().__init__(tools, job["role"], job["allowed_tools"])
        self.visible = set(visible)
        self.quota = job["tool_quota"]
        self.used = 0

    def execute(self, name, arguments, actor):
        with self.tools.lock:
            if self.used >= self.quota:
                self.journal.event("plan_tool_quota", actor=actor, tool=name)
                return {"error": "worker_tool_quota", "message": "Return a handoff from existing evidence."}
            self.used += 1
            ref = arguments.get("source", "") if isinstance(arguments, dict) else ""
            if name == "read" and isinstance(ref, str) and ref.startswith("S") and ref[1:].isdigit():
                if ref not in self.visible and ref not in self.source_ids:
                    self.journal.event("plan_scope_denied", actor=actor, tool=name)
                    return {"error": "unobserved_source", "message": "Search for the document first."}
        return super().execute(name, arguments, actor)


class PlannedCoordinator(Coordinator):
    """Both variants share a research plan. The intervention removes only the graph edges."""

    fact_key_limit = PLANNED_FACT_KEYS

    def _plan(self, max_jobs, capacity):
        roles = [s for s in self.catalog.public() if s["role"] not in ("writer", "verification")]
        messages = [
            {"role": "system", "content": self.catalog.common + "\n" + self.catalog.files["agents/planner.md"]},
            {"role": "user", "content": self.user},
            {"role": "user", "content": json.dumps({"max_jobs": max_jobs, "worker_model_calls": capacity,
                "templates": roles}, ensure_ascii=False)}]
        schema = plan_schema([s["role"] for s in roles], max_jobs)
        client, journal = self.client, self.client.journal
        budget = client.budget
        # Cache only the initial response, never tool results, facts, grades or downstream decisions.
        key = sha256(json.dumps([journal.meta.get("task_id"), journal.meta.get("repeat"), messages, schema],
                                sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        path = None
        if journal.meta.get("pair_plans"):
            directory = journal.path.parent / "batches" / journal.meta["batch_id"] / "plans"
            directory.mkdir(exist_ok=True)
            path = directory / (key + ".json")
        start = time.perf_counter()
        guard = _PLAN_LOCKS[int(key[:8], 16) % len(_PLAN_LOCKS)] if path else nullcontext()
        with guard:
            if path and path.is_file():
                record = json.loads(path.read_bytes())
                reserved = budget.reserve_model(3000)
                budget.settle_output(reserved, record["tokens"])
                budget.take("model_http_attempts")
                waited = time.perf_counter() - start
                # Same nominal wall-clock allowance even when the paired plan was already available.
                budget.started -= max(0.0, record["seconds"] - waited)
                self.replay = {**record, "wait_seconds": waited}
                journal.event("shared_plan_replayed", actor="planner", owner=record["owner"], key=key,
                              tokens=record["tokens"], wait_seconds=waited)
            else:
                before = budget.snapshot()
                mark = time.perf_counter()
                message = client.chat(messages, tools=[schema], actor="planner", output_cap=3000)
                elapsed = time.perf_counter() - mark
                try:
                    requested, error = parse_jobs(message), None
                except (KeyError, TypeError, ValueError) as exc:
                    requested, error = [], str(exc)
                cost = client.metrics()
                record = dict(owner=journal.run_id, jobs=requested, error=error, key=key,
                              seconds=elapsed, tokens=budget.snapshot()["output_tokens"] - before["output_tokens"],
                              accounting=cost["by_actor"].get("planner", {}), priced=cost["cost_usd"] is not None)
                if path:
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(client.settings.sanitize(record), ensure_ascii=False), encoding="utf8")
                    tmp.replace(path)
        return record

    def worker_market(self):
        return self.initial_market

    def worker_sources(self, job, dependencies):
        visible = self.initial_sources.union(*(set(p.get("source_ids", [])) for p in dependencies))
        return [s for s in self.tools.evidence() if s["id"] in visible]

    def scoped_tools(self, job, dependencies):
        return PlannedTools(self.tools, job, {s["id"] for s in self.worker_sources(job, dependencies)})

    def validate(self, proposed, max_jobs, capacity, tool_capacity):
        if len(proposed) > max_jobs or any(not isinstance(j, dict) for j in proposed):
            raise ValueError("Invalid number of jobs or job type")
        ids = [j.get("task_id") for j in proposed]
        if any(not isinstance(t, str) or not t.strip() for t in ids) or len(set(ids)) != len(ids):
            raise ValueError("Task IDs must be unique")
        raw = [j.get("max_calls", 3) for j in proposed]
        if any(type(n) is not int or not 1 <= n <= 4 for n in raw):
            raise ValueError("Invalid requested quota")
        calls = allocate(raw, capacity)
        tools = allocate([3 * n for n in calls], tool_capacity)
        seen = set()
        for index, src in enumerate(proposed):
            role = src.get("role")
            if not isinstance(role, str) or role not in self.catalog.roles or role in ("verification", "writer"):
                raise ValueError("Invalid research template")
            parents = src.get("depends_on", [])
            if not isinstance(parents, list) or not all(isinstance(p, str) and p in seen for p in parents):
                raise ValueError("List every parent before its children")
            seen.add(ids[index])
        # Stage all registrations first, so a rejected graph cannot partially execute.
        for i, src in enumerate(proposed):
            args = {**src, "max_calls": calls[i]}
            owned = args.get("owns")
            # A calculation may repeat an input key owned by an explicit parent.
            # Keep the original owner and require at least one distinct new output.
            inputs = []
            if (src["role"] in {"calculator", "fundamental", "market"}
                    and isinstance(owned, list) and 1 <= len(owned) <= self.fact_key_limit
                    and all(isinstance(k, str) and 1 <= len(k) <= 160 for k in owned)):
                parents = {self.task_id(p) for p in src.get("depends_on", [])}
                keys = [k.strip().casefold() for k in owned]
                inputs = [k for k in keys if self.owners.get(k) in parents]
                if inputs:
                    args["owns"] = [k for k in keys if k not in inputs]
            job = self.register(args, set(self.jobs), capacity, emit=False)
            if inputs:
                job["input_keys"] = list(dict.fromkeys(inputs))
            job.update(tool_quota=tools[i])
        return calls

    def run(self):
        from .pipeline import agent
        journal, budget = self.client.journal, self.client.budget
        self.initial_sources = {s["id"] for s in self.tools.evidence()}
        self.initial_market = market_results(self.tools)
        self.replay = None
        cut = self.ablation == "planner-no-dependencies"
        # The phase already excludes the common independent review and revision tail.
        remaining = budget.phase_model_limit - budget.snapshot()["model_calls"]
        if remaining < 4:
            raise ValueError("Explicit planning needs at least four calls before review")
        gap = 2 if remaining >= 9 else 1
        capacity = remaining - 1 - gap - 1
        available_tools = max(0, budget.limits.tool_calls - budget.snapshot()["tool_calls"] - 4)
        max_jobs = min(4, self.catalog.execution["max_tasks"], capacity, available_tools)
        record = self._plan(max_jobs, capacity)
        error = record.get("error")
        try:
            self.validate(record["jobs"], max_jobs, capacity, available_tools)
        except (KeyError, TypeError, ValueError) as exc:
            error = str(exc)
            self.jobs.clear()
            self.owners.clear()
            self.task_aliases.clear()
        if error:
            journal.event("plan_rejected", actor="planner", error=error)
        plan = dict(key=record["key"], owner=record["owner"], replayed=self.replay is not None,
                    requested=record["jobs"], error=error, cut=cut, call_capacity=capacity,
                    gap_reserve=gap, writer_reserve=1, tail_reserve=budget.tail_calls,
                    output_tail_reserve=budget.tail_tokens, plan_seconds=record["seconds"],
                    plan_tokens=record["tokens"], plan_accounting=record["accounting"],
                    plan_priced=record["priced"], wait_seconds=(self.replay or {}).get("wait_seconds", 0))
        calls, pending = [], {}
        for job in self.jobs.values():
            if cut:
                job["depends_on"] = []
            call = {"id": "plan-" + job["task_id"]}
            calls.append(call)
            pending[job["task_id"]] = (call, job)
            journal.event("task_assigned", actor="coordinator", assignment=job.copy())
        plan["allocated"] = [j.copy() for j in self.jobs.values()]
        journal.write_json("plan.json", plan)
        journal.event("plan_ready", actor="planner", jobs=len(self.jobs), cut=cut,
                      edges=sum(len(j["depends_on"]) for j in self.jobs.values()), capacity=capacity)
        self.save()
        if pending:
            old_calls, old_tokens = budget.tail_calls, budget.tail_tokens
            extra = min(2400, max(0, (budget.limits.output_tokens - old_tokens) // 6))
            budget.hold_tail(old_calls + gap, old_tokens + extra)
            try:
                self.execute_pending(calls, {}, pending, [])
            finally:
                budget.hold_tail(old_calls, old_tokens)
        # This pass may fill factual gaps, but cannot add workers or restore removed edges.
        count = budget.phase_model_limit - budget.snapshot()["model_calls"] - 1
        if count > 0:
            instruction = ("Check the board for missing evidence, wrong periods, and arithmetic. "
                           "Use public tools only for material gaps. Finish with a brief readiness memo. "
                           "Do not write the article. The writer receives source records and calculations.")
            if not calls:
                instruction = ("Research the full question directly. Search, read primary sources, calculate "
                               "and check all required inputs before the final writing pass.")
            agent(self.client, self.tools, self.user, "coordinator", instruction,
                  min(gap, count) if calls else count, extra=self.context(), comparisons=self.comparisons)
        return self.synthesize()
