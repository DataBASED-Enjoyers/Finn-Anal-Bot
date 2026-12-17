"""File-backed agent templates and evidence-linked handoffs; no extra model calls."""
import hashlib
import json
from pathlib import Path
import re

import yaml

from finmas_config import ROOT, ConfigError
from .article import cited_source_ids, link_citations
from .market_analysis import ANALYSIS_TOOLS

PUBLIC_TOOLS = {"search", "read", "market_data", "cbr_data", "calculate"} | ANALYSIS_TOOLS
DISCARDED_HANDOFF_ISSUES = {"uncited_finding", "worker_output_truncated"}


class AgentCatalog:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        directory = self.root / "agents"
        try:
            self.registry = yaml.safe_load((directory / "registry.yaml").read_text(encoding="utf-8"))
            if self.registry.get("version") != 1 or not isinstance(self.registry.get("roles"), dict):
                raise ValueError("registry version/roles")
            self.execution = self.registry["execution"]
            if set(self.execution) != {"max_tasks", "max_parallel", "max_worker_calls"}:
                raise ValueError("execution keys")
            for name, maximum in [("max_tasks", 12), ("max_parallel", 8), ("max_worker_calls", 6)]:
                if type(self.execution[name]) is not int or not 1 <= self.execution[name] <= maximum:
                    raise ValueError("execution." + name)
            self.roles = self.registry["roles"]
            self.aliases = self.registry.get("aliases", {})
            self.files = {"agents/registry.yaml": (directory / "registry.yaml").read_text(encoding="utf-8")}
            for name, spec in self.roles.items():
                if not re.fullmatch(r"[a-z][a-z_]{1,31}", name) or not isinstance(spec, dict):
                    raise ValueError("role identifier/spec")
                if not isinstance(spec.get("tools"), list) or not set(spec["tools"]) <= PUBLIC_TOOLS:
                    raise ValueError("role tools: " + name)
                if not all(isinstance(spec.get(k), str) and spec[k].strip() for k in ["title", "description", "prompt"]):
                    raise ValueError("role description/prompt: " + name)
                path = directory / spec["prompt"]
                if path.parent.resolve() != directory.resolve() or path.suffix != ".md":
                    raise ValueError("prompt must be a Markdown file in agents/")
                self.files[path.relative_to(self.root).as_posix()] = path.read_text(encoding="utf-8")
            if any(k in self.roles or v not in self.roles for k, v in self.aliases.items()):
                raise ValueError("invalid role aliases")
            for name in ["common.md", "coordinator.md", "handoff.md", "planner.md"]:
                self.files["agents/" + name] = (directory / name).read_text(encoding="utf-8")
            for name in ["brief.md", "research.md", "visuals.md"]:
                self.files["report_templates/" + name] = (self.root / "report_templates" / name).read_text(encoding="utf-8")
        except (OSError, KeyError, TypeError, AttributeError, ValueError, yaml.YAMLError) as error:
            raise ConfigError("Invalid agents/registry.yaml or prompt files: " + str(error)) from error
        payload = json.dumps(self.files, sort_keys=True, ensure_ascii=False).encode()
        self.sha256 = hashlib.sha256(payload).hexdigest()
        self.common = self.files["agents/common.md"]
        self.coordinator = self.files["agents/coordinator.md"]
        self.handoff = self.files["agents/handoff.md"]
        self.report_instruction = ("Write the complete financial research article now. Use the extended template for explanations, comparisons, reconciliations, timelines and forecasts. "
            "Use only collected evidence available by cutoff. Do not claim evaluation or task success. Do not continue an unfinished draft.\n\n"
            + self.files["report_templates/brief.md"] + "\n\n" + self.files["report_templates/research.md"]
            + "\n\n" + self.files["report_templates/visuals.md"])

    def resolve(self, role):
        return self.aliases.get(role, role)

    def spec(self, role):
        resolved = self.resolve(role)
        if resolved not in self.roles:
            raise ValueError("Unknown role: " + str(role))
        return self.roles[resolved]

    def prompt(self, role):
        return self.files["agents/" + self.spec(role)["prompt"]]

    def public(self):
        return [{"role": role, **{k: v for k, v in spec.items() if k != "prompt"}}
                for role, spec in self.roles.items()]

    def snapshot(self, journal):
        journal.write_json("prompts.json", {"sha256": self.sha256, "files": self.files})
        journal.write_json("agent_manifest.json", {"sha256": self.sha256,
            "roles": self.public(), "aliases": self.aliases, "execution": self.execution,
            "files": {name: hashlib.sha256(text.encode()).hexdigest() for name, text in self.files.items()}})


def _strings(value, limit=12, chars=1200):
    return [str(x)[:chars] for x in value[:limit] if isinstance(x, (str, int, float))] if isinstance(value, list) else []


def build_handoff(job, report, sources, observed_ids=(), structured_results=()):
    """Resolve only registered citations. Structural validation is not fact checking."""
    raw = report.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    structured = isinstance(parsed, dict) and isinstance(parsed.get("summary"), str)
    tool_only = isinstance(parsed, dict) and "last_tool_results_summary" in parsed
    summary = parsed["summary"] if structured else (
        "Получены результаты инструментов; отдельное модельное саммари не сформировано в пределах квоты."
        if tool_only else report)
    summary = summary[:4000]
    # Structured handoffs carry the sources actually cited by the worker.
    # Search hits merely encountered in the same response are not its evidence.
    issues, requested = [], set() if structured else set(observed_ids)
    requested.update(cited_source_ids(report))
    index = {s["id"]: s for s in sources}
    findings = []
    if structured:
        requested.update(_strings(parsed.get("source_ids", [])))
        for value in parsed.get("findings", [])[:10] if isinstance(parsed.get("findings"), list) else []:
            if not isinstance(value, dict) or not isinstance(value.get("claim"), str):
                issues.append("invalid_finding")
                continue
            finding = {"claim": value["claim"][:1400], "kind": value.get("kind", "fact")}
            if finding["kind"] not in {"fact", "calculation", "interpretation"}:
                issues.append("invalid_finding_kind")
                finding["kind"] = "interpretation"
            for key in ["value", "unit", "period", "expression"]:
                if isinstance(value.get(key), (str, int, float)):
                    finding[key] = str(value[key])[:800]
            ids = _strings(value.get("source_ids", []))
            requested.update(ids)
            finding["source_ids"] = list(dict.fromkeys(ids))
            findings.append(finding)
    for source_id in requested:
        if source_id not in index:
            issues.append("unknown_source:" + str(source_id))
        elif index[source_id].get("temporal_status") == "after_cutoff":
            issues.append("future_source:" + source_id)
    allowed = {k: s for k, s in index.items() if k in requested and s.get("temporal_status") != "after_cutoff"}
    links = [{k: s.get(k) for k in ["id", "title", "url", "published_at", "retrieval_level", "temporal_status"]}
             for s in sorted(allowed.values(), key=lambda s: int(s["id"][1:]))]
    def link(text):
        return link_citations(text, {sid: f"<{source['url']}>" for sid, source in allowed.items()})
    for finding in findings:
        finding["source_ids"] = [k for k in finding["source_ids"] if k in allowed]
        finding["citations"] = [{"id": k, "url": allowed[k]["url"]} for k in finding["source_ids"]]
        if finding["kind"] in {"fact", "interpretation"} and not finding["source_ids"]:
            issues.append("uncited_finding")
    result = {"schema": "finmas.handoff.v1", "task_id": job["task_id"],
        "role": job.get("template", job["role"]), "summary": summary,
        "summary_markdown": link(summary), "findings": findings,
        "source_ids": [s["id"] for s in links], "sources": links,
        "missing_evidence": _strings(parsed.get("missing_evidence", [])) if structured else [],
        "warnings": _strings(parsed.get("warnings", [])) if structured else [],
        "issues": sorted(set(issues)), "format": "structured" if structured else "tool_results" if tool_only else "legacy_memo",
        "structured_results": list(structured_results)[:10],
        "validation_scope": "registered references and cutoff only; claim support requires evaluation"}
    if structured and isinstance(parsed.get("draft_markdown"), str):
        result["draft_markdown"] = parsed["draft_markdown"][:9000]
    return result
