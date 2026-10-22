"""Local research console, comparison jobs and live diagnostic journals."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

from finmas_config import ROOT, load_settings
from . import __version__
from .core import Journal, Limits, utc_now
from .agents import AgentCatalog
from .experiments import evaluate_batch, load_tasks, prepare_corpus, run_benchmark
from .pipeline import article_markdown, run_research, validate_citations
from .rendering import article_fragments, article_html
from .timepolicy import TimePolicy, timestamp


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def corpus_catalog():
    paths = [ROOT / "data/evidence_rf12_v1.json", *sorted((ROOT / "corpora").glob("*.json"))]
    catalog = []
    for index, path in enumerate(paths):
        data = read_json(path)
        if not isinstance(data, dict) or data.get("schema") != 1:
            continue
        identifier = "rf12-reference-v1" if path.name == "evidence_rf12_v1.json" else "saved-" + hashlib.sha256(path.name.encode()).hexdigest()[:12]
        name = "RF12 · первичные источники" if identifier == "rf12-reference-v1" else path.stem
        catalog.append({"id": identifier, "path": str(path), "name": name,
            "track": data.get("track", "collected"), "task_ids": data.get("task_ids", []),
            "documents": len(data.get("documents", [])), "evidence_gaps": len(data.get("collection_errors", []))})
    return catalog


def make_server(settings, runs_root, port=8000):
    root = Path(runs_root)
    root.mkdir(parents=True, exist_ok=True)
    worker = ThreadPoolExecutor(max_workers=1)
    assets = Path(__file__).with_name("web")
    cancels = {}
    example = ROOT / "examples/recorded_single"

    def locate(run_id):
        return example if run_id == "example-single" else root / run_id

    def run_view(directory, run_id):
        run = read_json(directory / "run.json", {})
        if not run:
            return None
        run = dict(run)
        run.update(run_id=run_id, is_recorded=run_id == "example-single")
        notices = list(dict.fromkeys(n for n in run.get("notices", []) if isinstance(n, str)))
        if run_id == "example-single":
            notices.append("Записанный реальный Single v0.3. Содержит обрезку и нарушение даты; не является результатом исправленной версии.")
        state = run.get("state")
        if run.get("error"):
            notices.append(run["error"])
        final_actor = {"mas": "analyst", "coordinated": "coordinator", "single": "single", "workflow": "workflow"}.get(run.get("mode"))
        reason = run.get("validation", {}).get("final_finish_reason")
        if state == "completed" and (reason == "length" or not reason and final_actor in run.get("truncated_actors", [])):
            state = "partial"
            notices.append("Финальный ответ обрезан лимитом токенов.")
        sources = read_json(directory / "sources.json", [])
        policy = TimePolicy(run.get("as_of"))
        cited = set(run.get("validation", {}).get("cited_source_ids", []))
        future = [s["id"] for s in sources if s["id"] in cited and policy.assess(s)["temporal_status"] == "after_cutoff"]
        if future:
            notices.append("Цитируются источники после среза: " + ", ".join(future))
            if state == "completed":
                state = "partial"
        run.update(display_state=state, notices=notices)
        grade = read_json(directory / "grade.json")
        if grade:
            run["evaluation"] = {key: grade.get(key) for key in ["reason", "facts_score", "citations_score", "passed", "rubric_version"]}
        live = read_json(directory / "live_metrics.json")
        if state in {"running", "queued"} and live:
            run["metrics"] = live
        return run

    def profile(data):
        selected = data.get("profile") or settings.model_name
        result = load_settings(settings.config_path, settings.env_path, selected)
        if not result.api_key:
            raise ValueError("Заполните ключ модели в .env. Для просмотра записанного примера ключ не нужен.")
        return result

    def corpus_path(identifier):
        if not identifier or identifier == "live":
            return None
        value = next((c for c in corpus_catalog() if c["id"] == identifier), None)
        if value is None:
            raise ValueError("Корпус не найден; обновите список")
        return Path(value["path"])

    def queue(kind, parameters, operation):
        journal = Journal(root / "jobs", settings, {"kind": kind, "state": "queued", "parameters": parameters})
        stop = threading.Event()
        cancels[journal.run_id] = stop
        def execute():
            if stop.is_set():
                journal.finish(state="cancelled")
                return
            journal.meta.update(state="running")
            journal.write_json("run.json", journal.meta)
            try:
                result = operation(journal, stop)
                journal.finish(state="cancelled" if stop.is_set() else "completed", result=result)
            except Exception as error:
                journal.event("job_error", error=settings.redact(error))
                journal.finish(state="failed", error=settings.redact(error))
        worker.submit(execute)
        return journal.run_id

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, status, value, content_type="application/json; charset=utf-8"):
            body = value if isinstance(value, bytes) else json.dumps(settings.sanitize(value), ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                self.get()
            except (ValueError, OSError, KeyError) as error:
                self.send(400, {"error": settings.redact(error)})

        def get(self):
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/":
                return self.send(200, (assets / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path in {"/assets/app.js", "/assets/app.css", "/assets/report.css"}:
                name = path.rsplit("/", 1)[-1]
                return self.send(200, (assets / name).read_bytes(), "application/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8")
            if path == "/api/health":
                return self.send(200, {"status": "ok", "version": __version__, "at": utc_now(), "profile": settings.model_name,
                    "model": settings.api_model, "model_key_configured": bool(settings.api_key), "web_key_configured": bool(settings.web_api_key),
                    "limits": asdict(Limits.from_settings(settings))})
            if path == "/api/examples":
                return self.send(200, load_tasks("rf12"))
            if path == "/api/catalog":
                tasks = {name: load_tasks(name) for name in ["rf12", "fsc12", "dev"]}
                agents = AgentCatalog()
                return self.send(200, {"tasks": tasks, "agents": agents.public(), "agent_execution": agents.execution,
                    "corpora": [{k:v for k,v in c.items() if k != "path"} for c in corpus_catalog()]})
            if path == "/api/runs":
                values = []
                for file in sorted(root.glob("*/run.json"), reverse=True)[:100]:
                    value = run_view(file.parent, file.parent.name)
                    if value and value.get("question"):
                        values.append(value)
                if (example / "run.json").exists():
                    values.append(run_view(example, "example-single"))
                return self.send(200, values)
            if path == "/api/batches":
                values = []
                for file in sorted(root.glob("batches/*/summary.json"), reverse=True)[:30]:
                    data = read_json(file)
                    if data:
                        batch = read_json(file.parent / "batch.json", {})
                        values.append({**data, "id": file.parent.name, "state": batch.get("state"), "dataset": batch.get("dataset"), "retrieval": batch.get("retrieval")})
                return self.send(200, values)
            if path == "/api/jobs":
                return self.send(200, [read_json(f) for f in sorted(root.glob("jobs/*/run.json"), reverse=True)[:30]])
            if path == "/api/diagnostics":
                reports = []
                for file in sorted((ROOT / "diagnostics").glob("*.json"), key=lambda p:p.stat().st_mtime, reverse=True)[:15]:
                    data = read_json(file, {})
                    if isinstance(data, dict) and isinstance(data.get("probes"), list):
                        reports.append({"name": file.name, "report": data})
                recorded = read_json(ROOT / "examples/network_observations.json", [])
                reports += recorded
                return self.send(200, reports)
            match = re.fullmatch(r"/api/batches/([A-Za-z0-9_-]+)", path)
            if match:
                directory = root / "batches" / match[1]
                batch = read_json(directory / "batch.json")
                if not batch:
                    return self.send(404, {"error": "Сравнение не найдено"})
                for result in batch.get("results", []):
                    result["quality"] = read_json(root / result["run_id"] / "run.json", {}).get("quality")
                return self.send(200, {"batch": batch, "summary": read_json(directory / "summary.json", {})})
            match = re.fullmatch(r"/api/runs/([A-Za-z0-9_-]+)(/article)?", path)
            if match:
                directory = locate(match[1])
                run = run_view(directory, match[1])
                if not run:
                    return self.send(404, {"error": "Запуск не найден"})
                if match[2]:
                    report = directory.joinpath("draft.md").read_text(encoding="utf-8") if directory.joinpath("draft.md").exists() else ""
                    sources = read_json(directory / "sources.json", [])
                    policy = TimePolicy(run.get("as_of"))
                    for source in sources:
                        source.update(policy.assess(source))
                    fragments = article_fragments(report, sources)
                    return self.send(200, {**fragments, "sources": sources, "run": run})
                after = max(0, int(parse_qs(parsed.query).get("after", ["0"])[0]))
                events = []
                file = directory / "events.jsonl"
                if file.exists():
                    for line in file.read_text(encoding="utf-8").splitlines():
                        try:
                            event = json.loads(line)
                            if event["seq"] > after:
                                events.append(event)
                        except ValueError:
                            continue
                        if len(events) >= 40:
                            break
                return self.send(200, {"run": run, "events": events, "coordination": read_json(directory / "coordination.json"), "next_after": events[-1]["seq"] if events else after})
            match = re.fullmatch(r"/runs/([A-Za-z0-9_-]+)/(article\.html|article\.md|metrics\.json|live_metrics\.json|validation\.json|sources\.json|events\.jsonl|grade\.json|run\.json|research_memos\.json|coordination\.json|handoffs\.json|agent_manifest\.json|prompts\.json)", path)
            if match:
                directory, filename = locate(match[1]), match[2]
                file = directory / filename
                if filename == "article.html" and (directory / "draft.md").exists():
                    run = run_view(directory, match[1])
                    body = article_html((directory / "draft.md").read_text(), read_json(directory / "sources.json", []), run.get("question", "FinMAS"), run.get("notices"), metadata=run)
                    return self.send(200, settings.redact(body).encode(), "text/html; charset=utf-8")
                if file.exists():
                    return self.send(200, file.read_bytes(), "text/plain; charset=utf-8")
            match = re.fullmatch(r"/runs/batches/([A-Za-z0-9_-]+)/(report\.html|summary\.json|batch\.json)", path)
            if match:
                file = root / "batches" / match[1] / match[2]
                if file.exists():
                    return self.send(200, file.read_bytes(), "text/html; charset=utf-8" if file.suffix == ".html" else "application/json; charset=utf-8")
            return self.send(404, {"error": "Not found"})

        def do_POST(self):
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                return self.send(403, {"error": "Cross-origin submissions disabled"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 50000:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Expected a JSON object")
                self.post(data)
            except (ValueError, AttributeError, TypeError, OSError) as error:
                self.send(400, {"error": settings.redact(error)})

        def post(self, data):
            match = re.fullmatch(r"/api/jobs/([A-Za-z0-9_-]+)/cancel", self.path)
            if match:
                event = cancels.get(match[1])
                if event:
                    event.set()
                return self.send(200, {"cancel_requested": bool(event)})
            if self.path == "/api/runs":
                question, mode = data.get("question", "").strip(), data.get("mode", "coordinated")
                cutoff = data.get("as_of") or utc_now()
                if not question or len(question) > 12000 or mode not in {"workflow", "single", "mas", "coordinated"} or timestamp(cutoff) is None:
                    raise ValueError("Проверьте вопрос, режим и дату с часовым поясом")
                selected, corpus = profile(data), corpus_path(data.get("corpus"))
                journal = Journal(root, selected, {"question": question, "mode": mode, "state": "queued", "quality": "not_evaluated"})
                def execute():
                    try:
                        run_research(selected, question, mode, cutoff, data.get("language", "ru"), root,
                                     corpus=corpus, journal=journal)
                    except Exception as error:
                        journal.event("run_error", error=selected.redact(error))
                        journal.finish(state="failed", error=selected.redact(error))
                worker.submit(execute)
                return self.send(202, {"run_id": journal.run_id})
            if self.path == "/api/bench":
                selected = profile(data)
                dataset, ids = data.get("dataset", "rf12"), data.get("ids") or None
                if dataset not in {"rf12", "fsc12", "dev"}:
                    raise ValueError("Unknown dataset")
                tasks = load_tasks(dataset, ids)
                modes, repeats = data.get("modes", ["workflow", "single", "coordinated"]), data.get("repeats", 2)
                if type(repeats) is not int or not 1 <= repeats <= 5 or not isinstance(modes, list) or not modes or set(modes) - {"workflow", "single", "mas", "coordinated"} or len(set(modes)) != len(modes):
                    raise ValueError("Выберите режимы и 1–5 повторов")
                if data.get("ablation") and (data["ablation"] not in {"no-events", "no-messages"} or modes not in [["mas"], ["coordinated"]]):
                    raise ValueError("Абляция применяется отдельно, только к MAS")
                corpus = corpus_path(data.get("corpus"))
                if corpus and {t["id"] for t in tasks} - set(read_json(corpus, {}).get("task_ids", [])):
                    raise ValueError("Корпус не подготовлен для выбранных задач")
                def operation(job, stop):
                    def progress(batch):
                        job.meta.update(batch_id=batch["id"], completed=len(batch["results"]), total=len(batch["plan"]), current=batch.get("current"))
                        job.write_json("run.json", job.meta)
                    batch = run_benchmark(selected, dataset, ids, modes, repeats, root, corpus,
                                          ablation=data.get("ablation") or None, on_progress=progress, stop_event=stop)
                    if data.get("evaluate") and not stop.is_set():
                        job.meta["phase"] = "evaluation"
                        job.write_json("run.json", job.meta)
                        evaluate_batch(selected, batch, root)
                    return {"batch_id": batch.name}
                job_id = queue("benchmark", {"dataset": dataset, "tasks": len(tasks), "episodes": len(tasks)*len(modes)*repeats, "evaluate": bool(data.get("evaluate"))}, operation)
                return self.send(202, {"job_id": job_id})
            if self.path == "/api/eval":
                selected = profile(data)
                identifier = data.get("batch", "")
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                    raise ValueError("Invalid batch ID")
                directory = root / "batches" / identifier
                if not (directory / "batch.json").exists():
                    raise ValueError("Сравнение не найдено")
                force = bool(data.get("force"))
                def operation(job, stop):
                    job.meta["phase"] = "evaluation"
                    job.write_json("run.json", job.meta)
                    evaluate_batch(selected, directory, root, force=force)
                    return {"batch_id": identifier}
                return self.send(202, {"job_id": queue("evaluation", {"batch": identifier, "force": force}, operation)})
            if self.path == "/api/prepare":
                selected = profile(data)
                dataset = data.get("dataset", "rf12")
                if dataset not in {"rf12", "fsc12", "dev"}:
                    raise ValueError("Unknown dataset")
                load_tasks(dataset, data.get("ids"))
                destination = ROOT / "corpora" / (dataset + "-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + ".json")
                def operation(job, stop):
                    return prepare_corpus(selected, dataset, data.get("ids"), destination, root)
                return self.send(202, {"job_id": queue("preparation", {"dataset": dataset}, operation)})
            if self.path == "/api/diagnostics":
                paid = bool(data.get("paid"))
                report = ROOT / "diagnostics" / ("doctor-ui-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + ".json")
                def operation(job, stop):
                    command = [sys.executable, str(ROOT / "scripts/doctor.py"), "--config", str(settings.config_path),
                               "--env-file", str(settings.env_path), "--model", settings.model_name,
                               "--public-timeout", "15", "--out", str(report)]
                    if paid:
                        command.append("--paid")
                    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
                    job.event("doctor_output", output=settings.redact(result.stdout), error=settings.redact(result.stderr), exit_code=result.returncode)
                    if result.returncode:
                        raise ValueError(result.stderr[:1500])
                    return {"report": report.name}
                return self.send(202, {"job_id": queue("diagnostics", {"paid": paid}, operation)})
            return self.send(404, {"error": "Not found"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.worker = worker
    return server


def serve(settings, runs_root, port=8000):
    server = make_server(settings, runs_root, port)
    print(f"FinMAS {__version__}: http://127.0.0.1:{server.server_port} · model={settings.api_model}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗавершение текущих запросов…", flush=True)
    finally:
        server.server_close()
        server.worker.shutdown(wait=True)
