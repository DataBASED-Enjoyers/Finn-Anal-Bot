#!/usr/bin/env python3
"""Build a small curated RF evidence track from primary public sources, no LLM/gold."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import urllib.request
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bs4 import BeautifulSoup
from pypdf import PdfReader
from finmas.experiments import seeded_numeric_records, write_json


# These are source facts, not answers or grading criteria. All architectures see
# the same curated track. The live-search track remains a separate experiment.
PAGES = [
    ("cbr_april", "https://www.cbr.ru/press/pr/?file=25042025_133000key.htm", "2025-04-25T13:30:00+03:00",
     "Банк России · решение по ключевой ставке · 25 апреля 2025",
     "25 апреля 2025 года Банк России оставил ключевую ставку на уровне 21,00% годовых. "
     "Регулятор отмечал замедление текущего роста цен при сохранении высокого инфляционного давления. "
     "За первый квартал текущий рост цен с сезонной корректировкой составлял 8,3% в годовом пересчёте, "
     "базовой инфляции — 8,9%. Оценка годовой инфляции на 21 апреля — 10,3%. "
     "Спрос продолжал превышать возможности предложения. Инфляционные ожидания оставались повышенными. "
     "Устойчивость дезинфляции пока не была установлена. Следующее заседание было запланировано на 6 июня.",
     ["21", "8,3", "10,3"]),
    ("x5_annual", "https://www.x5.ru/wp-content/uploads/2026/03/x5_q4_2025_financial_results_rus.pdf", "2026-03-20",
     "X5 · годовые финансовые результаты 2025 · МСФО",
     "20 марта 2026 года X5 опубликовала годовые результаты за 2025 год. "
     "Консолидированная выручка по МСФО: 4 642 034 млн рублей за 2025 год; годовой рост — 18,8%. "
     "В отчёте указано, что консолидированная финансовая отчётность аудирована Б1. "
     "Выручка цифровых бизнесов за год составляла 285,7 млрд рублей, доля в консолидированной выручке — 6,2%. "
     "Скорректированная рентабельность EBITDA до МСФО 16 составляла 6,1%; чистый долг/EBITDA до МСФО 16 — 0,84х. "
     "Годовые и квартальные показатели, а также показатели до и после МСФО 16 в документе приведены отдельно.",
     ["4642034", "18,8"]),
    ("magnit", "https://www.magnit.com/ru/shareholders-and-investors/key-figures/", None,
     "Магнит · основные финансовые показатели · выручка 2025",
     "В разделе финансовых показателей Магнита опубликован годовой темп роста выручки за 2025 год: 15,3%. "
     "Компания отдельно публикует показатели за другие годы и кварталы. Темп выручки не является показателем прибыли "
     "или полной сравнительной оценкой эффективности бизнеса.",
     ["15,3"]),
    ("ynv", "https://nebius.com/newsroom/ynv-announces-successful-completion-of-the-divestment-of-its-russia-based-businesses", "2024-07-15",
     "Yandex N.V. · final closing of Russian business divestment · 15 July 2024",
     "On 15 July 2024 Yandex N.V. announced the second and final closing of the sale of its Russia-based businesses. "
     "It sold its remaining minority interest of approximately 28% in the target, fully disposing of its remaining interest. "
     "The second closing consideration included 94.9 million Class A shares and approximately USD 180 million in cash, "
     "paid in Chinese yuan outside Russia. Total transaction cash proceeds were USD 2.8 billion, with 162.5 million "
     "consideration shares. Retained international businesses were to develop under the Nebius Group name subject to shareholder approval.",
     ["28%", "second and final"]),
    ("x5_bonds", "https://www.x5.ru/ru/news/x5-razmestila-korporativnye-obligaczii-na-summu-15-mlrd-rublej/", "2026-10-19T15:10:00+03:00",
     "X5 · размещение облигаций 003P-23 · 19 октября 2026",
     "19 октября 2026 года X5 сообщила о размещении рублёвых облигаций ООО ИКС 5 ФИНАНС серии 003P-23 "
     "объёмом 15 млрд рублей. Купон установлен на уровне 14,4% годовых, купонный период ежемесячный, оферта через 12 месяцев. "
     "Средства планировалось использовать на текущие расходы и общекорпоративные цели. Организатор — Банк Синара. "
     "В релизе названы рейтинги ruAAA, AAA (RU), AAA.ru.",
     ["14,4", "15"]),
    ("x5_preliminary", "https://www.x5.ru/ru/news/x5-obyavlyaet-o-roste-vyruchki-na-130-v-3-kv-2026-g/", "2026-10-16T10:00:00+03:00",
     "X5 · предварительные операционные результаты 3 квартала 2026",
     "16 октября 2026 года X5 объявила предварительные консолидированные операционные результаты "
     "и чистую розничную выручку за третий квартал и девять месяцев, завершившиеся 30 сентября 2026 года. "
     "Объявленный рост выручки в третьем квартале — 13,0% год к году. В примечании компании указано: "
     "результаты предварительные, аудиторы их не рассматривали. Это сообщение фиксирует дату и содержание раскрытия; "
     "само по себе оно не доказывает причину изменения биржевой цены.",
     ["13,0", "предварительн"]),
]


def collect(definition):
    key, url, published, title, summary, expected = definition
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "FinMAS evidence preparation/0.4"})
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError("source exceeds 2 MB")
        if url.endswith(".pdf"):
            reader = PdfReader(BytesIO(raw))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        else:
            soup = BeautifulSoup(raw, "html.parser")
            for node in soup(["script", "style", "nav", "footer", "header"]):
                node.decompose()
            text = soup.get_text(" ", strip=True)
        normalized = re.sub(r"\s+", "", text.lower()).replace(".", ",")
        for value in expected:
            if re.sub(r"\s+", "", value.lower()).replace(".", ",") not in normalized:
                raise ValueError("expected source fact not found: " + value)
        return {"key": key, "url": url, "title": title, "text": summary, "published_at": published,
                **({"observation_end": "2025-12-31"} if key == "magnit" else {}),
                "retrieved_at": datetime.now(timezone.utc).isoformat(), "retrieval_level": "curated_primary_facts",
                "raw_sha256": hashlib.sha256(raw).hexdigest(), "raw_bytes": len(raw),
                "summary_method": "human-written factual summary, checked against downloaded primary source; not full page text",
                "date_limit": "Date unknown for a mutable investor page" if not published else None}
    except Exception as error:
        return {"key": key, "url": url, "error": type(error).__name__, "message": str(error)}


def build(destination):
    if destination.exists():
        raise ValueError("Choose a new output filename; frozen packs are not overwritten")
    records = seeded_numeric_records()
    docs = []
    for record in records:
        args, value = record["arguments"], record["value"]
        if record["name"] == "market_data":
            url = f"https://iss.moex.com/iss/history/engines/stock/markets/{args['market']}/boards/{args['board']}/securities/{args['symbol']}.json?" + urlencode({"from": args["start"], "till": args["end"], "iss.meta": "off"})
            title = f"MOEX · {args['symbol']} · {args['board']} · исторические цены {args['start']} — {args['end']}"
            text = json.dumps(value, ensure_ascii=False)
            observed = args["end"]
        else:
            day = datetime.fromisoformat(args["date"])
            url = "https://www.cbr.ru/scripts/XML_daily.asp?" + urlencode({"date_req": day.strftime("%d/%m/%Y")})
            title, text, observed = "Банк России · официальные курсы валют · 20 октября 2026 · USD", value, args["date"]
        docs.append({"url": url, "title": title, "text": text, "observation_end": observed,
                     "retrieved_at": "2026-10-21", "retrieval_level": "structured_api"})
    snapshot = json.loads((ROOT / "data/numeric_snapshots/cbr_keyrate_20261020.json").read_text(encoding="utf-8"))
    key_url = snapshot["source_url"]
    key_value = {"date": snapshot["date"], "key_rate_percent_per_year": snapshot["key_rate_pct"]}
    records.append({"name": "cbr_data", "arguments": {"date": snapshot["date"], "kind": "key_rate", "currency": "USD"}, "value": key_value})
    docs.append({"url": key_url, "title": "Банк России · ключевая ставка · 20 октября 2026", "text": json.dumps(key_value, ensure_ascii=False),
                 "observation_end": snapshot["date"], "retrieval_level": "structured_api", "raw_sha256": snapshot["raw_sha256"]})
    errors = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for result in pool.map(collect, PAGES):
            print(result["key"] + ": " + ("FAILED " + result["message"] if "error" in result else "verified"), flush=True)
            if "error" in result:
                errors.append(result)
            else:
                docs.append(result)
    # Reuse the user's actual, successful CBR extraction from the supplied run.
    records.append({"name": "cbr_data", "arguments": {"date": "2025-04-25", "kind": "key_rate", "currency": "USD"},
                    "value": {"date": "2025-04-25", "key_rate_percent_per_year": 21.0}})
    # Separately recovered from the official release's search index on 2026-10-21.
    # Do not relabel this as a successful direct fetch on later rebuilds.
    docs.append({"key": "gazprom_board", "url": "https://www.gazprom.ru/press/news/2025/may/article581520/",
        "title": "Газпром · рекомендация совета директоров к собранию акционеров · 22 мая 2025",
        "published_at": "2025-05-22", "retrieved_at": "2026-10-21", "retrieval_level": "official_search_excerpt",
        "text": "22 мая 2025 года совет директоров Газпрома рекомендовал общему собранию акционеров не распределять прибыль по итогам 2024 года и не объявлять и не выплачивать дивиденды. Сообщение касалось подготовки заочного голосования общего собрания. В этой публикации зафиксирована рекомендация совета директоров; решение самого общего собрания в ней не приведено.",
        "summary_method": "Paraphrase of indexed official release. Date cross-checked against the official investor listing. Full page could not be fetched directly.",
        "direct_access_status": "timeout", "date_provenance_url": "https://www.gazprom.ru/investors/"})
    errors.append({"url": "https://www.gazprom.ru/press/news/2025/may/article581520/",
                   "error": "direct_page_unavailable",
                   "message": "RF08 is supported by an indexed official excerpt; full direct page retrieval remains unavailable."})
    pack = {"schema": 1, "created_at": datetime.now(timezone.utc).isoformat(), "track": "curated_primary_evidence",
            "task_ids": [f"RF{i:02}" for i in range(1,13)], "documents": docs, "structured_records": records,
            "collection_errors": errors, "known_collection_cost_usd": 0, "collection_cost_complete": True,
            "policy": "Curated primary facts and raw numerical captures, no gold/rubrics. This track tests retrieval/analysis on a fixed corpus, not open-web search. Unknown dates and missing evidence are retained honestly.",
            "point_in_time_limit": "Historical observations and later captures do not constitute a complete archive of what every page contained at the cutoff."}
    write_json(destination, pack)
    print(f"Saved {destination}: {len(docs)} documents, {len(errors)} known evidence gaps")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "data/evidence_rf12_v1.json")
    build(parser.parse_args().out)
