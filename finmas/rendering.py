"""One safe article renderer for the browser and downloadable HTML."""
import html
import re
from markdown_it import MarkdownIt


def article_fragments(report, sources):
    known = {s["id"] for s in sources}
    linked = re.sub(r"\[(S\d+)\](?!\()", lambda m: f"[{m[1]}](#source-{m[1]})" if m[1] in known else m[0], report)
    parser = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    tokens = parser.parse(linked)
    toc, sequence = [], 0
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            sequence += 1
            anchor = f"section-{sequence}"
            token.attrSet("id", anchor)
            text = tokens[index+1].content
            if token.tag != "h1":
                toc.append({"id": anchor, "text": text, "level": int(token.tag[1:])})
    rendered = parser.renderer.render(tokens, parser.options, {})
    rendered = re.sub(r'<a href="#source-(S\d+)">', r'<a class="citation" data-source="\1" href="#source-\1">', rendered)
    return {"html": rendered, "toc": toc}


EXPORT_CSS = """*{box-sizing:border-box}body{margin:0;background:#f7f7f5;color:#222922;font:16px/1.8 system-ui,sans-serif}
main{max-width:900px;margin:42px auto;padding:42px 58px;background:#fff;border:1px solid #e7e8e4;border-radius:12px}
h1{font-size:32px;line-height:1.25;letter-spacing:-.8px;margin:0 0 28px}h2{font-size:23px;line-height:1.4;margin-top:36px}
h3{font-size:18px}a{color:#24766b;text-decoration:none}a:hover{text-decoration:underline}
.citation{display:inline-block;font:11px/1.5 system-ui;border-radius:4px;background:#eaf3ee;padding:1px 5px;margin:0 2px;vertical-align:super}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;border-bottom:1px solid #dce2da;padding:10px 12px}
th{background:#f4f6f2}pre{overflow:auto;background:#f4f6f3;border:1px solid #e1e5df;border-radius:7px;padding:16px}
blockquote{border-left:3px solid #91b7a9;margin:20px 0;padding:0 20px;color:#52635a}
.source{border-top:1px solid #e3e7e0;padding:15px 0;font-size:14px}.source small{display:block;color:#6b786c;margin-top:4px}
details{margin-top:8px}summary{cursor:pointer}.source pre{font-size:12px;white-space:pre-wrap;max-height:360px}
.notice{background:#fff7e5;color:#835a17;padding:12px 16px;border:1px solid #e8d5a3;border-radius:8px;margin:0 0 26px;font-size:14px}
@media(max-width:700px){main{margin:0;padding:24px;border:0;border-radius:0}h1{font-size:26px}table{display:block;overflow:auto}}"""


def article_html(report, sources, title="FinMAS", notices=None):
    body = article_fragments(report, sources)["html"]
    banner = "".join('<div class="notice">' + html.escape(n) + "</div>" for n in (notices or []))
    cited = set(re.findall(r"\[(S\d+)\]", report))
    ordered = sorted(sources, key=lambda s: (s["id"] not in cited, int(s["id"][1:])))
    evidence = "<h2>Источники</h2>"
    for source in ordered:
        evidence += f'<div class="source" id="source-{html.escape(source["id"])}"><a href="{html.escape(source["url"], quote=True)}" target="_blank" rel="noreferrer noopener">[{html.escape(source["id"])}] {html.escape(source["title"])}</a>'
        label = "Цитируется" if source["id"] in cited else "Найден, не цитируется"
        evidence += f'<small>{label} · {html.escape(source.get("retrieval_level", "unknown"))} · {html.escape(source.get("temporal_status", "unknown"))}</small>'
        evidence += "<details><summary>Сохранённое содержимое</summary><pre>" + html.escape(source.get("text", "")) + "</pre></details></div>"
    return '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>' + html.escape(title) + "</title><style>" + EXPORT_CSS + "</style><main>" + banner + body + evidence + "</main></html>"
