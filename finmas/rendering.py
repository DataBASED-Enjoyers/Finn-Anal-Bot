"""One safe article renderer for the browser and downloadable HTML."""
import html
import re
from pathlib import Path
from datetime import datetime, timedelta, timezone
from markdown_it import MarkdownIt
from .article import link_citations
from .net import safe_url
from .reporting import FENCE, validate_block, render_block, visual_validation


def article_fragments(report, sources):
    targets = {s["id"]: f"#source-{s['id']}" for s in sources}
    parser = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    env = {}
    tokens = parser.parse(report, env)
    toc, sequence, lead, visual_html = [], 0, False, {}
    for index, token in enumerate(tokens):
        if token.type == "inline":
            linked = link_citations(token.content, targets)
            if linked != token.content:
                token.children = []
                parser.inline.parse(linked, parser, env, token.children)
        if token.type == "fence" and token.info.strip() == FENCE:
            token.type = "html_block"
            marker = f'<!--finmas-visual-{index}-->'
            visual_html[marker] = render_block(validate_block(token.content, sources), sources)
            token.content = marker
        if token.type == "heading_open":
            sequence += 1
            anchor = f"section-{sequence}"
            token.attrSet("id", anchor)
            text = tokens[index+1].content
            if token.tag != "h1":
                toc.append({"id": anchor, "text": text, "level": int(token.tag[1:])})
        if token.type == "paragraph_open" and token.level == 0 and not lead:
            token.attrSet("class", "report-lead")
            lead = True
        if token.type == "td_open" and index + 1 < len(tokens):
            text = tokens[index + 1].content.strip()
            if re.fullmatch(r"[+−–\-]?[\d\s.,]+(?:\s*(?:%|₽|руб\.?|млн|млрд|RUB|USD|EUR|п\.?\s*п\.?))*", text):
                token.attrSet("class", "numeric-cell")
    rendered = parser.renderer.render(tokens, parser.options, env)
    rendered = re.sub(r'<a href="#source-(S\d+)">', r'<a class="citation" data-source="\1" href="#source-\1">', rendered)
    def table(match):
        count = len(re.findall(r"<th(?:\s|>)", match[1].split("</thead>")[0]))
        return '<div class="report-table" data-columns="' + str(count) + '" role="region" aria-label="Таблица показателей" tabindex="0"><table>' + match[1] + '</table></div>'
    rendered = re.sub(r"<table>([\s\S]*?)</table>", table, rendered)
    for marker, body in visual_html.items():
        rendered = rendered.replace(marker, body)
    cited = sorted(set(re.findall(r'data-source="(S\d+)"', rendered)) & targets.keys())
    return {"html": rendered, "toc": toc, "visuals": visual_validation(report, sources), "linked_source_ids": cited}


EXPORT_CSS = """*{box-sizing:border-box}body{margin:0;background:#edf1ed;color:#23382f;font:16px/1.8 system-ui,sans-serif}
main{max-width:980px;margin:40px auto 72px;padding:40px 64px 56px;background:#fff;border:1px solid #dce5dd;border-radius:18px;box-shadow:0 18px 70px #193b2610}
.report-masthead{display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap;align-items:center;padding-bottom:22px;margin-bottom:30px;border-bottom:2px solid #296a55;font:11px/1.6 system-ui;color:#5c7064}
.report-brand{font-size:14px;letter-spacing:2px;font-weight:750;color:#296a55}.report-context{max-width:75%;font-size:11px}
h1{font-size:35px;line-height:1.22;letter-spacing:-1px;margin:0 0 24px}h2{font-size:23px;line-height:1.4;margin:38px 0 17px;letter-spacing:-.4px}h3{font-size:18px}
p{margin:0 0 19px}.report-lead{padding:20px 24px;background:#f0f6f0;border-left:3px solid #39775f;border-radius:0 10px 10px 0;font-size:17px;line-height:1.85}
a{color:#24745c;text-decoration:none}a:hover{text-decoration:underline}.citation{display:inline-block;font:10px/1.6 system-ui;border-radius:4px;background:#e6f1e8;padding:1px 5px;margin:0 2px;vertical-align:super}
.report-table{overflow:auto;border:1px solid #dce6dd;border-radius:10px;margin:25px 0;font-variant-numeric:tabular-nums}.report-table:focus-visible{outline:2px solid #39775f;outline-offset:3px}
table{border-collapse:collapse;width:100%;font:13px/1.6 system-ui}th,td{text-align:left;border-bottom:1px solid #e2e9e2;padding:13px 15px;vertical-align:top}th{background:#eaf2ea;color:#2e5341;font-weight:650}tbody tr:nth-child(even){background:#f8faf7}tbody tr:last-child td{border-bottom:0}.numeric-cell{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;font-weight:600}
pre{overflow:auto;background:#f4f6f3;border:1px solid #e1e5df;border-radius:8px;padding:16px;font-size:13px}blockquote{border-left:3px solid #91b7a9;margin:22px 0;padding:2px 20px;color:#52635a}
.sources-heading{margin-top:46px;padding-top:24px;border-top:1px solid #dce5dd}.source{border:1px solid #e1e8e0;background:#fafcf9;padding:14px 18px;border-radius:9px;margin:10px 0;font-size:13px;overflow-wrap:anywhere}.source small{display:block;color:#6b786c;margin-top:4px}
details{margin-top:8px}summary{cursor:pointer;color:#516b59}.source pre{font-size:12px;white-space:pre-wrap;max-height:360px}.notice{background:#fff7e5;color:#835a17;padding:12px 16px;border:1px solid #e8d5a3;border-radius:8px;margin:0 0 26px;font-size:14px}
@media(max-width:700px){main{margin:0;padding:25px 21px;border:0;border-radius:0;box-shadow:none}h1{font-size:28px}.report-lead{padding:16px;font-size:16px}.report-context{max-width:100%}th,td{padding:10px 12px}.report-table[data-columns="4"] table,.report-table[data-columns="5"] table{min-width:560px}.report-table[data-columns="4"]:before,.report-table[data-columns="5"]:before{content:"Таблица прокручивается по горизонтали →";display:block;position:sticky;left:0;padding:7px 11px;font:10px/1.5 system-ui;color:#5c7064;background:#f4f8f2}}
@media print{body{background:white}main{border:0;box-shadow:none;margin:0;padding:0;max-width:none}.report-table{overflow:visible}h2,h3{break-after:avoid}tr,.source{break-inside:avoid}details{display:none}a{color:inherit}.report-lead,th{-webkit-print-color-adjust:exact;print-color-adjust:exact}}"""


EXPORT_CSS += "\n" + (Path(__file__).parent / "web/report.css").read_text(encoding="utf-8")


def article_html(report, sources, title="FinMAS", notices=None, metadata=None):
    fragments = article_fragments(report, sources)
    body = fragments["html"]
    banner = "".join('<div class="notice">' + html.escape(n) + "</div>" for n in (notices or []))
    cited = set(fragments["linked_source_ids"])
    ordered = sorted(sources, key=lambda s: (s["id"] not in cited, int(s["id"][1:])))
    evidence = '<h2 class="sources-heading">Источники и доказательства</h2>'
    levels = {"structured_api": "Числовые данные API", "full_page": "Извлечённая страница", "extracted_pdf": "Извлечённый PDF",
              "search_summary": "Поисковая выдержка", "curated_primary_facts": "Сводка первичных фактов",
              "official_search_excerpt": "Выдержка официального сайта", "snapshot": "Сохранённый источник"}
    dates = {"within_cutoff": "Дата в пределах среза", "before_cutoff": "Дата до среза",
             "after_cutoff": "После даты среза", "unknown": "Дата публикации не установлена"}
    for source in ordered:
        label_text = f'[{html.escape(source["id"])}] {html.escape(source["title"])}'
        try:
            link = safe_url(source.get("discovered_url") or source["url"])
        except ValueError:
            source_label = label_text
        else:
            source_label = f'<a href="{html.escape(link, quote=True)}" target="_blank" rel="noreferrer noopener">{label_text}</a>'
        evidence += f'<div class="source" id="source-{html.escape(source["id"])}">{source_label}'
        label = "Цитируется" if source["id"] in cited else "Найден, не цитируется"
        level = levels.get(source.get("retrieval_level"), "Уровень извлечения не указан")
        date = dates.get(source.get("temporal_status"), "Статус даты не установлен")
        evidence += f'<small>{label} · {html.escape(level)} · {html.escape(date)}</small>'
        evidence += "<details><summary>Сохранённое содержимое</summary><pre>" + html.escape(source.get("text", "")) + "</pre></details></div>"
    cutoff = (metadata or {}).get("as_of")
    if cutoff:
        try:
            cutoff = datetime.fromisoformat(str(cutoff).replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y, %H:%M МСК")
        except ValueError:
            pass
    context = ("Срез знаний: " + str(cutoff) + " · ") if cutoff else ""
    context += "Источников в тексте: " + str(len(cited & {s['id'] for s in sources}))
    masthead = '<header class="report-masthead"><span class="report-brand">FINMAS</span><span class="report-context">' + html.escape(context) + '</span></header>'
    return '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>' + html.escape(title) + "</title><style>" + EXPORT_CSS + "</style><main>" + masthead + banner + '<article class="article">' + body + '</article>' + evidence + "</main></html>"
