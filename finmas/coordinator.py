"""A bounded supervisor with explicit assignments and a shared evidence board."""
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import re
import threading

from .core import BudgetExceeded, trace_span
from .tools import SCHEMAS, tool_schema
from .evidence import evidence_view, tool_calculations
from .comparisons import PLAN_TOOL, PLAN_SCHEMA, PLAN_INSTRUCTION, MARKET_LOOKUP, CHECKED_WRITING
from .agents import AgentCatalog, build_handoff
from .market_analysis import market_results, market_writing_instruction, model_market_context


def delegate_schema(catalog):
    return tool_schema("delegate_research", "Delegate ONE bounded branch. Keep goal <=400 characters; shared question/cutoff are supplied automatically. Emit independent branches together. Runtime assigns IDs/quotas if omitted and preserves the final call.", {
        "task_id": {"type": "string", "description": "Optional short ID for dependencies, e.g. x5-2025. Runtime normalizes punctuation."},
        "role": {"type": "string", "enum": list(catalog.roles) + list(catalog.aliases)},
        "goal": {"type": "string", "description": "Entity, period, requested inputs and definitions only. <=400 characters; do not repeat the user question or general instructions."},
        "owns": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 6},
        "max_calls": {"type": "integer", "minimum": 1, "maximum": catalog.execution["max_worker_calls"], "description": "Optional desired calls (default 3); runtime fairly allocates available capacity."},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "verification_of": {"type": "string"},
        "reason": {"type": "string"},
    }, ["role", "goal", "owns"])


class ScopedTools:
    def __init__(self, tools, role, allowed_tools):
        self.tools, self.role, self.allowed_tools = tools, role, set(allowed_tools)
        self.source_ids = set()

    @property
    def journal(self):
        return self.tools.journal

    def execute(self, name, arguments, actor):
        if name not in self.allowed_tools:
            result = {"error": "role_tool_denied", "message": self.role + " cannot use " + str(name)}
            self.tools.journal.event("role_tool_denied", actor=actor, tool=name, result=result)
            return result
        result = self.tools.execute(name, arguments, actor)
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"id", "source_id"} and isinstance(item, str) and re.fullmatch(r"S\d+", item):
                        with self.tools.lock:
                            self.source_ids.add(item)
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(result)
        return result


class Coordinator:
    fact_key_limit = 6

    def __init__(self, client, tools, user, as_of, language, ablation=None, comparisons=None):
        self.client, self.tools, self.user = client, tools, user
        self.as_of, self.language, self.ablation = as_of, language, ablation
        self.catalog = getattr(client, "agent_catalog", None) or AgentCatalog()
        self.jobs, self.owners, self.rejections = {}, {}, []
        self.task_aliases = {}
        self.lock = threading.RLock()
        self.comparisons = comparisons
        self.writer_context = {}

    def board(self, include_reports=False, report_limit=None):
        with self.lock:
            jobs = [{k: v for k, v in job.items() if include_reports or k not in {"report", "handoff"}}
                    for job in self.jobs.values()]
            if report_limit is not None:
                for job in jobs:
                    if "handoff" in job:
                        job["handoff"] = self.compact_handoff(job["handoff"])
                        job.pop("report", None)
                    if "report" in job:
                        job["report_is_truncated"] = len(job["report"]) > report_limit
                        job["report"] = job["report"][:report_limit]
            return {"route": "team" if jobs else "direct", "tasks": jobs,
                    "fact_owners": dict(self.owners), "rejections": list(self.rejections),
                    "catalog_sha256": self.catalog.sha256, "execution": self.catalog.execution}

    def save(self):
        with self.lock:
            self.client.journal.write_json("coordination.json", self.board(include_reports=True))
            self.client.journal.write_json("handoffs.json", {k: j["handoff"] for k, j in self.jobs.items() if "handoff" in j})

    def reject(self, call, reason):
        result = {"error": "assignment_rejected", "message": str(reason)}
        self.rejections.append({"tool_call_id": call.get("id"), **result})
        self.client.journal.event("assignment_rejected", actor="coordinator", **result)
        return result

    def task_id(self, value):
        """Punctuation is a transport detail, not a failed research assignment."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError("task_id must be a nonempty string when supplied")
        if value in self.task_aliases:
            return self.task_aliases[value]
        normalized = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-_") or "task"
        if len(normalized) > 32 or normalized in self.task_aliases.values():
            normalized = normalized[:23] + "-" + hashlib.sha256(value.encode()).hexdigest()[:8]
        self.task_aliases[value] = normalized
        return normalized

    def register(self, args, all_ids, capacity, *, emit=True):
        if self.ablation == "no-delegation":
            raise ValueError("Delegation is disabled for this run")
        if not isinstance(args, dict):
            raise ValueError("Assignment must be an object")
        identifier, role = self.task_id(args.get("task_id", "task-" + str(len(self.jobs) + 1))), args.get("role")
        if identifier in self.jobs or len(self.jobs) >= self.catalog.execution["max_tasks"]:
            raise ValueError("task_id already exists or task limit reached")
        spec = self.catalog.spec(role)
        template = self.catalog.resolve(role)
        if self.ablation == "no-events" and template == "news":
            raise ValueError("Role is unavailable")
        goal, reason = args.get("goal"), args.get("reason", "Scoped evidence branch")
        if not isinstance(goal, str) or not 1 <= len(goal) <= 1400 or not isinstance(reason, str) or not 1 <= len(reason) <= 600:
            raise ValueError("A bounded goal and concrete reason are required")
        owns, dependencies = args.get("owns"), args.get("depends_on", [])
        if not isinstance(owns, list) or not 1 <= len(owns) <= self.fact_key_limit or not all(isinstance(k, str) and 1 <= len(k) <= 160 for k in owns):
            raise ValueError(f"owns must contain 1..{self.fact_key_limit} stable fact keys")
        owns = list(dict.fromkeys(k.strip().casefold() for k in owns))
        if not all(owns):
            raise ValueError("Empty fact key")
        if not isinstance(dependencies, list) or not all(isinstance(k, str) for k in dependencies):
            raise ValueError("Dependencies must be task IDs")
        dependencies = [k if k in all_ids else self.task_id(k) for k in dependencies]
        if not all(k in all_ids and k != identifier for k in dependencies):
            raise ValueError("Unknown or self dependency")
        verified = args.get("verification_of")
        if verified:
            verified = verified if verified in all_ids else self.task_id(verified)
        if spec.get("requires_dependencies") and not dependencies:
            raise ValueError("This analysis/writing/checking role needs explicit dependencies")
        if template == "verification":
            if not verified or verified not in dependencies:
                raise ValueError("Verification needs verification_of and a dependency on its owner")
            original = self.jobs.get(verified)
            if original is None or not set(owns) <= set(original["owns"]):
                raise ValueError("Verification must check facts owned by the named existing/earlier task")
        elif verified or any(k in self.owners for k in owns):
            raise ValueError("Fact already has an owner; use an explicit dependent verification")
        quota = args.get("max_calls", 3)
        if type(quota) is not int or not 1 <= quota <= self.catalog.execution["max_worker_calls"] or quota > capacity:
            raise ValueError("Worker call quota exceeds remaining shared capacity")
        job = {"task_id": identifier, "role": role, "goal": goal, "owns": owns,
               "depends_on": list(dict.fromkeys(dependencies)), "verification_of": verified,
               "reason": reason, "max_calls": quota, "status": "queued",
               "template": template, "role_title": spec["title"], "allowed_tools": sorted(spec["tools"])}
        self.jobs[identifier] = job
        if template != "verification":
            self.owners.update({k: identifier for k in owns})
        if emit:
            self.client.journal.event("task_assigned", actor="coordinator", assignment=job.copy())
        return job

    def worker(self, job):
        with trace_span(assignment_id=job["task_id"]):
            return self._worker(job)

    def worker_sources(self, job, dependencies):
        return self.tools.evidence()

    def worker_market(self):
        return market_results(self.tools)

    def scoped_tools(self, job, dependencies):
        return ScopedTools(self.tools, job["role"], job["allowed_tools"])

    def _worker(self, job):
        from .pipeline import agent, user_message
        actor = job["role"] + ":" + job["task_id"]
        with self.lock:
            job["status"] = "running"
        self.save()
        self.client.journal.event("task_started", actor=actor, task_id=job["task_id"])
        try:
            dependencies = [self.jobs[k] for k in job["depends_on"]]
            if any(p["status"] != "completed" for p in dependencies):
                raise ValueError("Dependency did not complete")
            extra = {"owned_facts": job["owns"], "reason": job["reason"],
                     "research_question": self.user,
                     "dependency_results": [self.job_result(p) for p in dependencies],
                     "known_sources": [{k: s.get(k) for k in ["id", "title", "retrieval_level"]}
                                       for s in self.worker_sources(job, dependencies)]}
            if job.get("input_keys"):
                extra["input_keys"] = job["input_keys"]
            if market := self.worker_market():
                extra["market_evidence"] = model_market_context(market)
            if self.ablation == "no-messages":
                for p in extra["dependency_results"]:
                    p.pop("report", None)
                    p.pop("handoff", None)
            instruction = self.catalog.prompt(job["role"]) + "\nOnly address your assignment and owned facts; the research_question is context, not a second assignment. Use read focus for exact metrics/periods. Keep the handoff concise: at most 6 findings, short citations, no reproduced source paragraphs or article draft.\n" + self.catalog.handoff
            if job["template"] == "writer":
                instruction += "\n" + self.catalog.report_instruction
            schemas = [s for s in SCHEMAS if s["function"]["name"] in job["allowed_tools"]]
            scoped = self.scoped_tools(job, dependencies)
            report = agent(self.client, scoped,
                           user_message(job["goal"], self.as_of, self.language), actor,
                           instruction, job["max_calls"], extra=extra, schemas=schemas, finish_memo=True,
                           memo_cap=3200 if job["template"] == "writer" else 2400)
            with self.tools.lock:
                records = [{k: r[k] for k in ["name", "arguments", "result"]} for r in self.tools.records
                           if r.get("actor") == actor and r.get("name") in {"calculate", "cbr_data", "market_data"} and "result" in r]
            # Only the template and assignment are repeated; histories remain local.
            handoff = build_handoff(job, report, self.tools.evidence(include_excluded=True), scoped.source_ids, records)
            if self.client.last_finish_reasons.get(actor) == "length":
                handoff["issues"].append("worker_output_truncated")
            with self.lock:
                job.update(status="completed", report=report, handoff=handoff, source_ids=handoff["source_ids"])
            self.client.journal.event("agent_handoff", actor=actor, task_id=job["task_id"],
                                      format=handoff["format"], source_ids=handoff["source_ids"], issues=handoff["issues"])
        except Exception as error:
            with self.lock:
                job.update(status="failed", error=self.client.settings.redact(error))
        self.client.journal.event("task_finished", actor=actor, task_id=job["task_id"], status=job["status"])
        self.save()
        return self.job_result(job)

    def job_result(self, job):
        result = {k: v for k, v in job.items() if k in {"task_id", "role", "status", "source_ids", "report", "handoff", "error"}}
        if self.ablation == "no-messages":
            result.pop("report", None)
            result.pop("handoff", None)
        elif "report" in result:
            result["report_is_truncated"] = len(result["report"]) > 2400
            result["report"] = result["report"][:2400]
        if "handoff" in result:
            result["handoff"] = self.compact_handoff(result["handoff"])
            result.pop("report", None)
        return result

    @staticmethod
    def compact_handoff(handoff):
        result = {k: v for k, v in handoff.items() if k not in {"summary_markdown", "structured_results"}}
        issues = set(handoff.get("issues", []))
        if "worker_output_truncated" in issues:
            result.update(findings=[], summary="", warnings=[], missing_evidence=[])
            result.pop("draft_markdown", None)
        elif "uncited_finding" in issues:
            result["findings"] = [f for f in handoff["findings"] if f["kind"] == "calculation" or f["source_ids"]]
            result["summary"] = ""
            result.pop("draft_markdown", None)
        # Calculations have no source page to read. Preserve their actual tool
        # result for dependent agents even when a one-call task had no summary.
        result["structured_results"] = []
        for record in handoff.get("structured_results", [])[-4:]:
            raw = json.dumps(record["result"], ensure_ascii=False)
            result["structured_results"].append({"tool": record["name"], "arguments": record["arguments"],
                "result_excerpt": raw[:1500], "is_truncated": len(raw) > 1500})
        return result

    @staticmethod
    def _invoke(call, operation, *args):
        with trace_span(provider_tool_call_id=call["id"]):
            return operation(*args)

    def dispatch(self, calls):
        results, pending, public = {}, {}, []
        parsed = []
        for call in calls:
            try:
                name = call["function"]["name"]
                args = json.loads(call["function"]["arguments"])
                parsed.append((call, name, args))
            except (KeyError, ValueError, TypeError) as error:
                results[call.get("id")] = self.reject(call, error)
        for call, name, args in parsed:
            if name == "delegate_research" and isinstance(args, dict):
                args.setdefault("task_id", "task-" + call["id"])
        all_ids = set(self.jobs) | {self.task_id(args["task_id"]) for _, name, args in parsed
                                  if name == "delegate_research" and isinstance(args, dict)
                                  and isinstance(args.get("task_id"), str) and args["task_id"].strip()}
        capacity = self.client.budget.phase_model_limit - self.client.budget.snapshot()["model_calls"] - 1
        delegates = [(call, args) for call, name, args in parsed if name == "delegate_research"
                     and isinstance(args, dict) and type(args.get("max_calls", 3)) is int
                     and 1 <= args.get("max_calls", 3) <= self.catalog.execution["max_worker_calls"]]
        # Reserve one review turn when doing so still leaves two calls per
        # research worker. Never raise the common episode budget.
        review_reserve = int(bool(delegates) and capacity >= sum(min(2, a.get("max_calls", 3)) for _, a in delegates) + 1)
        available = max(0, capacity - review_reserve)
        quotas = {call["id"]: 0 for call, _ in delegates}
        while available and any(quotas[c["id"]] < a.get("max_calls", 3) for c, a in delegates):
            for call, args in delegates:
                if available and quotas[call["id"]] < args.get("max_calls", 3):
                    quotas[call["id"]] += 1
                    available -= 1
        for call, name, args in parsed:
            if name == PLAN_TOOL and self.comparisons is not None:
                with trace_span(provider_tool_call_id=call["id"]):
                    results[call["id"]] = self.comparisons.declare(args, "coordinator", all_ids, self.task_id)
                continue
            if name != "delegate_research":
                public.append((call, name, args))
                continue
            try:
                if call["id"] in quotas:
                    requested = args.get("max_calls", 3)
                    allocated = quotas[call["id"]]
                    if allocated < 1:
                        raise ValueError("No worker capacity remains; use existing evidence for the final answer")
                    if requested != allocated:
                        self.client.journal.event("assignment_quota_adjusted", actor="coordinator",
                            task_id=args.get("task_id"), requested_calls=requested, allocated_calls=allocated)
                    args = {**args, "max_calls": allocated}
                with trace_span(provider_tool_call_id=call["id"]):
                    job = self.register(args, all_ids, capacity)
                capacity -= job["max_calls"]
                pending[job["task_id"]] = (call, job)
            except (TypeError, ValueError) as error:
                results[call["id"]] = self.reject(call, error)
        return self.execute_pending(calls, results, pending, public)

    def execute_pending(self, calls, results, pending, public):
        # Topological waves. Independent tasks in a wave run concurrently.
        # A cycle or rejected predecessor becomes an explicit error, never a wait.
        while pending or public:
            ready = [(call, job) for _, (call, job) in pending.items()
                     if all(d in self.jobs and self.jobs[d]["status"] in {"completed", "failed"} for d in job["depends_on"])]
            if not ready and not public:
                for call, job in pending.values():
                    job.update(status="failed", error="Unresolved/cyclic dependency")
                    self.client.journal.event("task_blocked", actor="coordinator", task_id=job["task_id"],
                                              depends_on=job["depends_on"], error=job["error"])
                    results[call["id"]] = self.job_result(job)
                break
            workers = [job["role"] + ":" + job["task_id"] for _, job in ready if job["max_calls"] > 1]
            reserved = self.client.budget.hold_worker_memos(workers)
            if reserved:
                self.client.journal.event("worker_memo_budget_reserved", actor="coordinator", reservations=reserved)
            try:
                with ThreadPoolExecutor(max_workers=self.catalog.execution["max_parallel"]) as pool:
                    operations = [(call, pool.submit(self._invoke, call, self.worker, job)) for call, job in ready]
                    operations += [(call, pool.submit(self._invoke, call, self.tools.execute, name, args, "coordinator")) for call, name, args in public]
                    for call, future in operations:
                        results[call["id"]] = future.result()
            finally:
                self.client.budget.hold_worker_memos([])
            for _, job in ready:
                pending.pop(job["task_id"])
            public = []
        self.save()
        return [{"role": "tool", "tool_call_id": call["id"],
                 "content": json.dumps(results[call["id"]], ensure_ascii=False)} for call in calls]

    def context(self):
        board = self.board(include_reports=self.ablation != "no-messages", report_limit=2400)
        preferred = {s for job in self.jobs.values() for s in job.get("source_ids", [])}
        market = market_results(self.tools)
        preferred |= {sid for outcome in market for sid in outcome["source_ids"]}
        with self.tools.lock:
            sources = [s.copy() for s in self.tools.sources.values()
                       if s.get("temporal_status") != "after_cutoff"]
        evidence = evidence_view(sources, self.user, preferred_ids=preferred)
        self.client.journal.write_json("evidence_context.json", {"evidence_text_limit_chars": 24000,
            "sources": [{"id": s["id"], "chars": len(s["text"]), "truncated": s["text_is_truncated"]} for s in evidence]})
        result = {"coordination": board,
                "evidence": evidence, "retrieval_errors": self.tools.errors,
                "shared_structured_results": tool_calculations(self.tools), "evidence_text_limit_chars": 24000}
        if market:
            result["checked_market_analytics"] = model_market_context(market)["checked_market_analytics"]
        return result

    def run(self):
        prompt = self.catalog.common + "\n" + self.catalog.coordinator + "\nAvailable templates:\n" + json.dumps(self.catalog.public(), ensure_ascii=False)
        delegation_enabled = self.ablation != "no-delegation"
        if self.ablation == "no-events":
            prompt += "\nAblation: the events role is disabled. Do not assign it."
        if not delegation_enabled:
            prompt += "\nDelegation is unavailable. Use the public research tools directly."
        if self.comparisons is not None:
            prompt += "\n" + PLAN_INSTRUCTION + "\n" + MARKET_LOOKUP
        if delegation_enabled:
            prompt += ("\nWhen the price window or filing depends on an unknown event date, assign the event lookup "
                       "before assigning the dependent quotes or filing task. Give the second task the event task ID "
                       "in depends_on. Use a direct call when the necessary date is already supplied.")
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": self.user}]
        if market := market_results(self.tools):
            messages.append({"role": "user", "content": json.dumps(model_market_context(market), ensure_ascii=False)})
        schemas = SCHEMAS + [delegate_schema(self.catalog)] if delegation_enabled else SCHEMAS
        if self.comparisons is not None:
            schemas = schemas + [PLAN_SCHEMA]
        instruction = ("Review completed assignments and gaps. Delegate only if capacity remains. A final writing call is reserved."
                       if delegation_enabled else "Review the evidence and gaps. A final writing call is reserved.")
        self.save()
        while self.client.budget.snapshot()["model_calls"] < self.client.budget.phase_model_limit - 1:
            available = self.client.budget.phase_model_limit - self.client.budget.snapshot()["model_calls"] - 2
            messages.append({"role": "user", "content": json.dumps({
                "worker_call_capacity_after_this_turn": max(0, available) if delegation_enabled else 0,
                "remaining_tool_calls": self.client.budget.limits.tool_calls - self.client.budget.snapshot()["tool_calls"],
                "board": self.board(), "instruction": instruction}, ensure_ascii=False)})
            try:
                message = self.client.chat(messages, tools=schemas, actor="coordinator", output_cap=2400)
            except BudgetExceeded:
                break
            messages.append(message)
            if message.get("tool_calls"):
                messages.extend(self.dispatch(message["tool_calls"]))
            elif (message.get("content") or "").strip():
                break
        return self.synthesize()

    def synthesize(self):
        if self.comparisons is not None:
            self.comparisons.resolve(self.jobs)
        self.writer_context = self.context()
        if self.comparisons is not None and self.comparisons.results:
            self.writer_context["checked_calculations"] = self.comparisons.visible()
        checked = any(r["status"] == "checked" for r in self.writer_context.get("checked_calculations", []))
        written = self.catalog.report_instruction + ("\n" + CHECKED_WRITING if checked else "")
        if self.writer_context.get("checked_market_analytics"):
            written += "\n" + market_writing_instruction(written, self.writer_context["checked_market_analytics"])
        plain = (self.ablation != "thinking-writer" and
                 self.client.settings.model_identity().get("documented_version") is not None and
                 bool(self.writer_context["evidence"] or self.writer_context["shared_structured_results"]))
        self.client.journal.event("phase", actor="coordinator", phase="writing")
        # A fresh writer context prevents replaying every tool response and plan.
        final_messages = [{"role": "system", "content": self.catalog.common + "\n" + written},
                          {"role": "user", "content": self.user},
                          {"role": "user", "content": json.dumps(self.writer_context, ensure_ascii=False)}]
        message = self.client.chat(final_messages, actor="coordinator", final=True,
                                   output_cap=self.client.settings.params.get("max_tokens", 4096),
                                   disable_thinking=plain)
        report = message.get("content") or ""
        self.client.journal.event("agent_finished", actor="coordinator", report=report)
        return report
