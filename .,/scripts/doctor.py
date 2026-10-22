#!/usr/bin/env python3
"""Small connectivity/protocol doctor. --paid opts into tiny inference/tool probes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas_config import ConfigError, init_local_files, load_settings
from finmas.net import classify_network_error, open_url


def cache_accounting(usage):
    """Preserve missing counters as unknown and validate the provider's split."""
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
    inconsistent = (
        prompt is not None and hit is not None and miss is not None
        and hit + miss != prompt
    )
    if inconsistent:
        result["issues"].append("cache_split_does_not_equal_prompt_tokens")
    if any(x.startswith("invalid:") for x in result["issues"]):
        result["status"] = "invalid"
    elif inconsistent:
        result["status"] = "inconsistent"
    elif result["issues"]:
        result["status"] = "incomplete"
    else:
        result["status"] = "complete"
    if result["status"] in {"complete", "incomplete"} and hit is not None and miss is not None and hit + miss > 0:
        result["cache_hit_fraction"] = hit / (hit + miss)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init", action="store_true", help="Create .env and config.yaml once without overwriting existing files; no HTTP requests.")
    parser.add_argument("--check-config", action="store_true", help="Validate configuration without HTTP requests.")
    parser.add_argument("--config", type=Path, help="YAML config path; defaults to project config.yaml.")
    parser.add_argument("--env-file", type=Path, help="Defaults to .env next to the YAML config.")
    parser.add_argument("--model", help="Choose a profile from models; otherwise use default_model.")
    parser.add_argument("--paid", action="store_true", help="Test tiny chat, tool-call round trip, Search and Fetch; may incur charges.")
    parser.add_argument("--out", type=Path, default=ROOT / "diagnostics/doctor.json")
    parser.add_argument("--timeout", type=float, help="Override timeout_seconds from the selected YAML model.")
    parser.add_argument("--ca-file", help="Override the certificate bundle from config/.env.")
    parser.add_argument("--only", nargs="+", help="Run only named probes, for example --only sber_ir gazprom_news.")
    parser.add_argument("--no-proxy", action="store_true", help="Ignore HTTP(S) proxy settings. Does not bypass a system VPN tunnel.")
    parser.add_argument("--public-timeout", type=float, help="Timeout for public sites; default network.public_timeout_seconds or 20 seconds.")
    args = parser.parse_args()
    if args.init:
        if args.config or args.env_file or args.model or args.paid:
            parser.error("--init creates the default project files; run other options separately")
        for filename, status in init_local_files().items():
            print(f"{filename}: {status}")
        return
    try:
        settings = load_settings(args.config, args.env_file, args.model)
    except ConfigError as error:
        parser.error(str(error))
    api_key, base, model = settings.api_key, settings.base_url, settings.api_model
    tools_base = settings.web_base_url
    timeout = args.timeout if args.timeout is not None else settings.timeout_seconds
    if timeout <= 0:
        parser.error("--timeout must be positive")
    public_timeout = args.public_timeout if args.public_timeout is not None else settings.network_options.get("public_timeout_seconds", 20)
    if public_timeout <= 0:
        parser.error("--public-timeout must be positive")
    config_summary = {
        "config_file": str(settings.config_path), "env_file": str(settings.env_path),
        "selected_model": settings.model_name, "requested_model": model,
        "base_url": base, "model_params": settings.params, "timeout_seconds": timeout,
        "api_key_configured": bool(api_key), "web_api_key_configured": bool(settings.web_api_key),
        "missing_key_env": settings.missing_key_env,
        "public_timeout_seconds": public_timeout,
        "proxy_mode": "disabled" if args.no_proxy or not settings.network_options.get("use_env_proxy", True) else "explicit" if settings.network_options.get("proxy_url") else "system_environment",
    }
    if args.check_config:
        print(json.dumps(settings.sanitize(config_summary), ensure_ascii=False, indent=2))
        return
    try:
        context = ssl.create_default_context(cafile=args.ca_file or settings.ca_file)
    except (OSError, ssl.SSLError) as error:
        parser.error("Cannot load the certificate bundle; check --ca-file or network.ca_file")

    def clean(value):
        return settings.redact(value)

    def request(name, url, payload=None, auth=False, kind=None, credential=None):
        started = time.perf_counter()
        record = {"name": name, "url": url, "method": "POST" if payload is not None else "GET"}
        headers = {"User-Agent": "FinMAS-Doctor/0.1"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        key = api_key if credential is None else credential
        if auth and key:
            headers["Authorization"] = "Bearer " + key
        if kind == "chat" and payload:
            record["effective_model_params"] = {
                k: v for k, v in payload.items() if k not in {"messages", "tools"}
            }
        try:
            req = urllib.request.Request(
                url, data=None if payload is None else json.dumps(payload).encode(),
                headers=headers, method=record["method"],
            )
            request_timeout = timeout if auth else min(timeout, public_timeout)
            record["timeout_seconds"] = request_timeout
            with open_url(req, timeout=request_timeout, context=context, network=settings.network_options, no_proxy=args.no_proxy) as response:
                record["http_status"] = response.status
                record["headers_seconds"] = round(time.perf_counter() - started, 4)
                record["request_id"] = response.headers.get("x-request-id") or response.headers.get("request-id")
                body = response.read(2_000_001)
                if len(body) > 2_000_000:
                    raise ValueError("Doctor response exceeds 2 MB; full content not inspected")
                record["bytes"] = len(body)
                record["state"] = "ok"
            data = None
            if kind in {"models", "history", "chat", "search", "fetch", "json"}:
                data = json.loads(body)
                if kind == "models":
                    if not isinstance(data.get("data"), list):
                        raise ValueError("Missing models.data list")
                    record["models"] = [x.get("id") for x in data["data"]]
                elif kind == "history":
                    history = data.get("history", {})
                    if not history.get("columns"):
                        raise ValueError("Missing history.columns")
                    if not history.get("data"):
                        record["state"] = "empty_data"
                    record["rows"] = len(history.get("data", []))
                elif kind == "chat":
                    if not data.get("choices"):
                        raise ValueError("Missing choices")
                    record.update({
                        "returned_model": data.get("model"), "usage": data.get("usage"),
                        "token_accounting": cache_accounting(data.get("usage")),
                        "finish_reason": data["choices"][0].get("finish_reason"),
                    })
                elif kind == "search":
                    if not isinstance(data.get("results"), list):
                        raise ValueError("Missing results list")
                    record["results"] = len(data["results"])
                    if not data["results"]:
                        record["state"] = "empty_data"
                elif kind == "fetch":
                    if not data.get("content"):
                        record["state"] = "empty_data"
                    record["content_chars"] = len(data.get("content", ""))
            elif kind == "xml":
                root = ET.fromstring(body)
                if root.tag != "ValCurs":
                    raise ValueError("Expected ValCurs")
                record["effective_date"] = root.attrib.get("Date")
                record["currencies"] = len(root)
            else:
                text = body.decode("utf-8", "replace").lower()
                if len(body) < 300 or "<html" not in text:
                    raise ValueError("Expected a nonempty HTML document")
                record["content_validation"] = "HTML envelope only; relevant facts still need parsing"
            return record, data
        except urllib.error.HTTPError as error:
            record["http_status"] = error.code
            record["state"] = "auth_required" if error.code == 401 and not api_key else "http_error"
            record["error"] = clean(error.read(1200).decode("utf-8", "replace"))
        except (socket.timeout, TimeoutError) as error:
            record.update(state="timeout", error=clean(error))
        except urllib.error.URLError as error:
            record.update(state=classify_network_error(error), error=clean(error.reason), error_type=type(error.reason).__name__)
        except (ValueError, KeyError, TypeError, ET.ParseError) as error:
            record.update(state="invalid_payload", error=clean(error))
        except Exception as error:
            record.update(state=classify_network_error(error), error=clean(error), error_type=type(error).__name__)
        finally:
            record["total_seconds"] = round(time.perf_counter() - started, 4)
        return record, None

    probes = [
        ("deepseek_models", base + "/models", True, "models"),
        ("moex_history", "https://iss.moex.com/iss/history/engines/stock/markets/shares/boards/TQBR/securities/SBER.json?from=2026-10-19&till=2026-10-20&iss.meta=off", False, "history"),
        ("cbr_rates", "https://www.cbr.ru/scripts/XML_daily.asp?date_req=20/10/2026", False, "xml"),
        ("cbr_keyrate", "https://www.cbr.ru/hd_base/KeyRate/", False, "html"),
        ("x5_ir", "https://www.x5.ru/ru/investors/financial-and-operational-results/", False, "html"),
        ("magnit_ir", "https://www.magnit.com/ru/shareholders-and-investors/key-figures/", False, "html"),
        ("sber_ir", "https://www.sberbank.com/investor-relations", False, "html"),
        ("gazprom_news", "https://www.gazprom.ru/press/news/2025/may/article581520/", False, "html"),
    ]
    valid_names = {item[0] for item in probes} | {"chat_smoke", "tool_call_generation", "tool_result_round_trip", "deepseek_search", "deepseek_fetch"}
    if args.only and set(args.only) - valid_names:
        parser.error("Unknown probe names: " + ", ".join(sorted(set(args.only) - valid_names)))
    if args.only:
        probes = [probe for probe in probes if probe[0] in args.only]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda x: request(x[0], x[1], auth=x[2], kind=x[3])[0], probes))

    chat_names = {"chat_smoke", "tool_call_generation", "tool_result_round_trip"}
    paid_model_selected = not args.only or bool(set(args.only) & chat_names)
    if args.paid and api_key and paid_model_selected:
        common = {**settings.params, "model": model, "stream": False}
        effort = settings.params.get("reasoning_effort")
        thinking = (
            effort != "none" if effort is not None
            else (settings.params.get("thinking") or {}).get("type") == "enabled"
        )
        maximum = settings.params.get("max_tokens", 4096)
        # Diagnostics cap output; all effective overrides are recorded per request.
        def cap(limit):
            return min(maximum, 2048 if thinking else limit)

        tiny, _ = request("chat_smoke", base + "/chat/completions", {
            **common, "max_tokens": cap(32),
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        }, auth=True, kind="chat")
        results.append(tiny)
        functions = [{
            "type": "function", "function": {
                "name": "add_test", "description": "Add two integers for a protocol test.",
                "parameters": {"type": "object", "properties": {
                    "a": {"type": "integer"}, "b": {"type": "integer"}
                }, "required": ["a", "b"]},
            },
        }]
        messages = [{"role": "user", "content": "Use add_test to add 3 and 4, then state the result."}]
        first, data = request("tool_call_generation", base + "/chat/completions", {
            **common, "max_tokens": cap(128), "messages": messages, "tools": functions,
            "tool_choice": "auto" if thinking else {"type": "function", "function": {"name": "add_test"}},
        }, auth=True, kind="chat")
        if data and first["state"] == "ok":
            try:
                message = data["choices"][0]["message"]
                calls = message.get("tool_calls") or []
                if len(calls) != 1 or calls[0]["function"]["name"] != "add_test":
                    raise ValueError("Expected exactly one add_test tool call")
                values = json.loads(calls[0]["function"]["arguments"])
                if type(values.get("a")) is not int or type(values.get("b")) is not int:
                    raise ValueError("Tool arguments must be integers")
                output = values["a"] + values["b"]
                if sorted([values["a"], values["b"]]) != [3, 4]:
                    raise ValueError("Model supplied different operands")
                first["tool_arguments_valid"] = True
                results.append(first)
                final, final_data = request("tool_result_round_trip", base + "/chat/completions", {
                    **common, "max_tokens": cap(64),
                    "messages": messages + [message, {
                        "role": "tool", "tool_call_id": calls[0]["id"], "content": json.dumps({"result": output})
                    }],
                }, auth=True, kind="chat")
                if final_data and final["state"] == "ok":
                    content = final_data["choices"][0]["message"].get("content") or ""
                    final["answer_contains_expected_result"] = "7" in content
                    if not final["answer_contains_expected_result"]:
                        final["state"] = "unexpected_answer"
                results.append(final)
            except (KeyError, ValueError, TypeError) as error:
                first.update(state="protocol_error", error=clean(error))
                results.append(first)
        else:
            results.append(first)
    else:
        results.append({
            "name": "model_protocol", "state": "not_tested",
            "reason": "Requires --paid and the selected model's api_key from .env. A 401 from /models only establishes HTTP reachability.",
        })
    if args.paid and tools_base and settings.web_api_key:
        for name, endpoint, payload, kind in [
            ("deepseek_search", "/v1/tools/search", {"query": "site:cbr.ru ключевая ставка", "count": 1, "need_content": False}, "search"),
            ("deepseek_fetch", "/v1/tools/fetch", {"url": "https://www.cbr.ru/hd_base/KeyRate/"}, "fetch"),
        ]:
            if args.only and name not in args.only:
                continue
            results.append(request(name, tools_base + endpoint, payload, True, kind, credential=settings.web_api_key)[0])
    else:
        results.append({
            "name": "deepseek_search_fetch", "state": "not_tested",
            "reason": "Requires --paid and web.base_url/web.api_key from YAML/.env.",
        })
    if args.only:
        # A selected chat probe runs and logs the complete tiny protocol sequence.
        results = [row for row in results if row["name"] in args.only or paid_model_selected and row["name"] in chat_names]
    report = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "api_key_configured": bool(api_key), "requested_model": model,
        "configuration": config_summary,
        "paid_probes_requested": args.paid, "probes": results,
        "limit": "This is a local probe, not evidence of solver quality or provider-internal timings.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(settings.sanitize(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for row in results:
        print(f"{row['name']}: {row['state']} HTTP={row.get('http_status', '-')} seconds={row.get('total_seconds', '-')}")
        if row.get("error"):
            print("  " + row["error"].replace("\n", " ")[:400])
    print(f"Saved {args.out}")


if __name__ == "__main__":
    main()
