"""Evidence-linked report blocks. Models supply data; Python owns markup and arithmetic."""
import ast
import html
import json
import math
import re

from markdown_it import MarkdownIt
from .tools import calculate

FENCE = "finmas-report"


def number(value, digits=2):
    text = f"{value:,.{digits}f}".rstrip("0").rstrip(".") if digits else f"{value:,.0f}"
    return text.replace(",", "\u202f").replace(".", ",").replace("-", "−")


def _text(item, key, maximum=300, required=False):
    value = item.get(key, "")
    if not isinstance(value, str) or len(value) > maximum or required and not value.strip():
        raise ValueError("invalid_" + key)
    return value.strip()


def _numeric(value):
    if type(value) not in {int, float} or not math.isfinite(value) or abs(value) > 1e20:
        raise ValueError("nonfinite_or_invalid_value")
    return value


def validate_block(raw, sources):
    """Check references/structure/derivations, never claim to verify source semantics."""
    result = {"metrics": [], "charts": [], "comparisons": [], "hero": None, "cards": [], "issues": [], "source_ids": []}
    try:
        if len(raw) > 24000:
            raise ValueError("block_too_large")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("invalid_report_version")
        records = payload.get("metrics")
        if not isinstance(records, list) or not 1 <= len(records) <= 12:
            raise ValueError("expected_1_to_12_metrics")
        known = {s["id"]: s for s in sources}
        pending, indexed, seen = [], {}, set()
        for i, record in enumerate(records):
            try:
                if not isinstance(record, dict):
                    raise ValueError("invalid_metric")
                name = _text(record, "id", 40, True)
                if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name) or name in seen:
                    raise ValueError("duplicate_or_invalid_metric_id")
                seen.add(name)
                metric = {k: _text(record, k, 600 if k == "note" else 180, k in {"label", "unit", "period"})
                          for k in ["label", "unit", "period", "note"]}
                metric["id"] = name
                digits = record.get("digits", 2)
                if type(digits) is not int or not 0 <= digits <= 6:
                    raise ValueError("invalid_digits")
                metric["digits"] = digits
                expression = _text(record, "expression", 200)
                if expression:
                    # No functions, attributes, indexing or arbitrary evaluation.
                    tree = ast.parse(expression, mode="eval")
                    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name,
                               ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.UAdd, ast.USub)
                    if len(list(ast.walk(tree))) > 60 or any(not isinstance(n, allowed) for n in ast.walk(tree)):
                        raise ValueError("invalid_expression")
                    inputs = list(dict.fromkeys(n.id for n in ast.walk(tree) if isinstance(n, ast.Name)))
                    if not inputs:
                        raise ValueError("calculation_requires_metric_inputs")
                    metric.update(expression=expression, input_ids=inputs, tree=tree)
                    if "value" in record:
                        metric["claimed_value"] = _numeric(record["value"])
                    pending.append(metric)
                else:
                    ids = record.get("source_ids")
                    if not isinstance(ids, list) or not ids or any(not isinstance(s, str) for s in ids):
                        raise ValueError("missing_metric_sources")
                    result["source_ids"].extend(ids)
                    if any(s not in known for s in ids):
                        raise ValueError("unknown_metric_source")
                    if any(known[s].get("temporal_status") == "after_cutoff" for s in ids):
                        raise ValueError("future_metric_source")
                    metric.update(value=_numeric(record.get("value")), source_ids=list(dict.fromkeys(ids)))
                    indexed[name] = metric
            except (ValueError, TypeError, SyntaxError, OverflowError) as error:
                result["issues"].append(f"metric_{i+1}: {error}")
        while pending:
            ready = [m for m in pending if all(k in indexed for k in m["input_ids"])]
            if not ready:
                result["issues"].append("unresolved_or_cyclic_calculation_inputs")
                break
            for metric in ready:
                pending.remove(metric)
                try:
                    # Substitute names with validated numbers before using the same
                    # restricted calculator as the public tool. No eval/exec.
                    class Substitute(ast.NodeTransformer):
                        def visit_Name(self, node):
                            return ast.copy_location(ast.Constant(indexed[node.id]["value"]), node)
                    numeric_expression = ast.unparse(Substitute().visit(metric.pop("tree")))
                    metric["value"] = _numeric(calculate(numeric_expression)["result"])
                    if "claimed_value" in metric and not math.isclose(metric.pop("claimed_value"), metric["value"],
                            rel_tol=1e-9, abs_tol=0.5 * 10 ** -metric["digits"]):
                        raise ValueError("calculation_result_mismatch")
                    metric["numeric_expression"] = numeric_expression
                    metric["source_ids"] = list(dict.fromkeys(s for k in metric["input_ids"] for s in indexed[k]["source_ids"]))
                    indexed[metric["id"]] = metric
                except (ValueError, TypeError, ArithmeticError) as error:
                    result["issues"].append(metric["id"] + ": " + str(error))
        result["metrics"] = list(indexed.values())
        hero = payload.get("hero")
        if hero is not None and (not isinstance(hero, str) or hero not in indexed):
            result["issues"].append("invalid_hero_reference")
        else:
            result["hero"] = hero
        cards = payload.get("cards", [k for k in indexed if k != result["hero"]][:3])
        if not isinstance(cards, list) or len(cards) > 4 or any(not isinstance(k, str) or k not in indexed for k in cards):
            result["issues"].append("invalid_card_references")
        else:
            result["cards"] = list(dict.fromkeys(k for k in cards if k != result["hero"]))
        comparisons = payload.get("comparisons", [])
        if not isinstance(comparisons, list) or len(comparisons) > 3:
            raise ValueError("expected_at_most_3_comparisons")
        for i, comparison in enumerate(comparisons):
            try:
                if not isinstance(comparison, dict):
                    raise ValueError("invalid_comparison")
                subject, baseline = comparison.get("subject_id"), comparison.get("baseline_id")
                if not isinstance(subject, str) or not isinstance(baseline, str) or subject not in indexed or baseline not in indexed or subject == baseline:
                    raise ValueError("invalid_comparison_references")
                a, b = indexed[subject], indexed[baseline]
                if a["unit"] != b["unit"] or a["period"] != b["period"]:
                    raise ValueError("incompatible_comparison_basis")
                kind, criterion = comparison.get("kind", "value"), comparison.get("criterion", "none")
                if kind not in {"growth", "rate", "value"} or criterion not in {"higher", "lower", "none"}:
                    raise ValueError("invalid_comparison_kind_or_criterion")
                if kind in {"growth", "rate"} and a["unit"] not in {"%", "percent"}:
                    raise ValueError("rates_require_percent_units")
                item = {k: _text(comparison, k, 600 if k == "note" else 180, k == "title")
                        for k in ["title", "subject", "baseline", "note"]}
                delta = _numeric(calculate(f'({a["value"]})-({b["value"]})')["result"])
                relative = _numeric(calculate(f'(({a["value"]})-({b["value"]}))/({b["value"]})*100')["result"]) if b["value"] > 0 and a["value"] >= 0 else None
                item.update(subject_id=subject, baseline_id=baseline, kind=kind, criterion=criterion,
                            delta=delta, relative=relative, delta_unit="п.п." if kind in {"growth", "rate"} else a["unit"],
                            source_ids=list(dict.fromkeys(a["source_ids"]+b["source_ids"])))
                item["reverse_relative"] = _numeric(calculate(f'(({b["value"]})-({a["value"]}))/({a["value"]})*100')["result"]) if a["value"] > 0 and b["value"] >= 0 else None
                item["subject"] = item["subject"] or a["label"]
                item["baseline"] = item["baseline"] or b["label"]
                result["comparisons"].append(item)
            except (ValueError, TypeError, ArithmeticError) as error:
                result["issues"].append(f"comparison_{i+1}: {error}")
        charts = payload.get("charts", [])
        if not isinstance(charts, list) or len(charts) > 4:
            raise ValueError("expected_at_most_4_charts")
        for i, chart in enumerate(charts):
            try:
                if not isinstance(chart, dict) or chart.get("type") not in {"bar", "share", "line"}:
                    raise ValueError("unsupported_chart_type")
                item = {k: _text(chart, k, 600 if k == "note" else 180, k == "title")
                        for k in ["title", "note"]}
                kind = item["type"] = chart["type"]
                ids = [chart.get("part_id"), chart.get("total_id")] if kind == "share" else chart.get("metric_ids")
                if not isinstance(ids, list) or not 2 <= len(ids) <= 12 or any(not isinstance(k, str) or k not in indexed for k in ids):
                    raise ValueError("invalid_chart_references")
                if len(set(ids)) != len(ids):
                    raise ValueError("duplicate_chart_points")
                points = [indexed[k] for k in ids]
                if len({p["unit"] for p in points}) != 1:
                    raise ValueError("incompatible_chart_units")
                if kind in {"bar", "share"} and len({p["period"] for p in points}) != 1:
                    raise ValueError("incompatible_chart_periods")
                if kind == "share" and (not 0 <= points[0]["value"] <= points[1]["value"] or points[1]["value"] <= 0):
                    raise ValueError("invalid_part_to_whole")
                if kind == "line":
                    from datetime import date
                    dates = [date.fromisoformat(p["period"]) for p in points]
                    if dates != sorted(set(dates)):
                        raise ValueError("line_requires_ordered_unique_iso_dates")
                item["metric_ids"] = ids
                result["charts"].append(item)
            except (ValueError, TypeError) as error:
                result["issues"].append(f"chart_{i+1}: {error}")
    except (ValueError, TypeError) as error:
        result["issues"].append(str(error))
    result["source_ids"] = sorted(set(result["source_ids"]))
    return result


def visual_validation(report, sources):
    blocks = [validate_block(t.content, sources) for t in MarkdownIt().parse(report)
              if t.type == "fence" and t.info.strip() == FENCE]
    return {"blocks": len(blocks), "metrics": sum(len(b["metrics"]) for b in blocks),
            "charts": sum(len(b["charts"]) for b in blocks),
            "comparisons": sum(len(b["comparisons"]) for b in blocks),
            "issues": [issue for b in blocks for issue in b["issues"]],
            "source_ids": sorted({s for b in blocks for s in b["source_ids"]}),
            "scope": "Structure, registered citations, cutoff, finite values and arithmetic; source support and unit semantics require review."}


def make_optional_visuals_safe(report, sources):
    """Remove invalid optional chart/comparison elements, retaining the narrative.

    A malformed metrics block is dropped with an explicit notice. Never amend
    source numbers or silently transform a factual assertion.
    """
    lines = report.splitlines(keepends=True)
    replacements = []
    for token in MarkdownIt().parse(report):
        if token.type != "fence" or token.info.strip() != FENCE:
            continue
        start, end = token.map
        raw = token.content
        before = validate_block(raw, sources)
        if not before["issues"]:
            continue
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
        candidate = dict(payload) if isinstance(payload, dict) else None
        if candidate is not None:
            candidate["charts"] = []
            candidate["comparisons"] = []
            # Optional cards and hero should not spoil otherwise sound figures.
            candidate["hero"] = None
            candidate["cards"] = []
            after = validate_block(json.dumps(candidate, ensure_ascii=False), sources)
        if candidate is not None and not after["issues"]:
            replacement = '```' + FENCE + '\n' + json.dumps(candidate, ensure_ascii=False) + '\n```\n'
            action = "removed_invalid_optional_visual_elements"
        else:
            replacement = '> Вспомогательная визуализация исключена: проверка данных или структуры не пройдена.\n'
            action = "removed_invalid_visual_block"
        replacements.append((start, end, replacement, {"action": action, "issues": before["issues"]}))
    for start, end, replacement, _ in reversed(replacements):
        lines[start:end] = [replacement]
    return ''.join(lines), [item[3] for item in replacements]


def citations(ids):
    return "".join(f'<a class="citation" data-source="{s}" href="#source-{s}">{s}</a>' for s in ids if re.fullmatch(r"S\d+", s))


def _value(metric):
    return number(metric["value"], metric["digits"])


def _data_table(points):
    rows = "".join(f'<tr><td>{html.escape(p["label"])}</td><td>{html.escape(p["period"])}</td>'
                   f'<td class="numeric-cell">{_value(p)} {html.escape(p["unit"])}</td><td>{citations(p["source_ids"])}</td></tr>' for p in points)
    return '<details class="ns-data"><summary>Данные и источники</summary><div class="report-table" data-columns="4" role="region" aria-label="Данные графика" tabindex="0"><table><thead><tr><th>Показатель</th><th>Период</th><th>Значение</th><th>Источник</th></tr></thead><tbody>' + rows + '</tbody></table></div></details>'


def _chart(chart, index, tones=None):
    points = [index[k] for k in chart["metric_ids"]]
    title, kind = html.escape(chart["title"]), chart["type"]
    header = f'<div class="ns-chart-head"><span class="ns-kicker">{html.escape(points[0]["period"]) if kind != "line" else "ДИНАМИКА"}</span><h3>{title}</h3></div>'
    if kind == "bar":
        low, high = min(0, min(p["value"] for p in points)), max(0, max(p["value"] for p in points))
        span = high - low or 1
        # Shared zero baseline and domain; no truncated bars or separate scales.
        zero = 100 * -low / span
        rows = []
        for i, p in enumerate(points):
            end = 100 * (p["value"] - low) / span
            left, width = min(zero, end), abs(end - zero)
            label = html.escape(p["label"])
            rows.append(f'<div class="ns-bar-row"><div class="ns-bar-label">{label}{citations(p["source_ids"])}</div>'
                        f'<div class="ns-track"><span class="ns-zero" style="left:{zero:.5f}%"></span>'
                        f'<span class="ns-bar ns-color-{i%4} {(tones or {}).get(p["id"], "")}" style="left:{left:.5f}%;width:{width:.5f}%"><span class="ns-tooltip">{label}: {_value(p)} {html.escape(p["unit"])}</span></span></div>'
                        f'<span class="ns-bar-value">{_value(p)}<small>{html.escape(p["unit"])}</small></span></div>')
        axis = '<div class="ns-axis"><span>' + number(low) + '</span><span>' + number((low+high)/2) + '</span><span>' + number(high) + ' ' + html.escape(points[0]["unit"]) + '</span></div>'
        plot = '<div class="ns-bars" role="img" aria-label="' + title + '; общая шкала от нуля">' + ''.join(rows) + axis + '</div>'
    elif kind == "share":
        part, total = points
        share = part["value"] / total["value"] * 100
        plot = f'<div class="ns-share-number">{number(share, 2)}<span>%</span></div><div class="ns-share-track" role="img" aria-label="{html.escape(part["label"])}: {number(share)}% от {html.escape(total["label"])}"><span style="width:{share:.6f}%"></span></div>'
        plot += f'<div class="ns-share-legend"><span><i></i>{html.escape(part["label"])}<b>{_value(part)} {html.escape(part["unit"])}</b></span><span><i></i>Остальное<b>{number(total["value"]-part["value"], total["digits"])} {html.escape(total["unit"])}</b></span></div>'
        plot += f'<p class="ns-annotation">Доля рассчитана: {_value(part)} / {_value(total)} × 100.{citations(list(dict.fromkeys(part["source_ids"]+total["source_ids"])))}</p>'
    else:
        from datetime import date
        days = [date.fromisoformat(p["period"]).toordinal() for p in points]
        low, high = min(p["value"] for p in points), max(p["value"] for p in points)
        span = high-low or max(abs(high)*0.01, 1)
        low, high = low-span*0.15, high+span*0.15
        coordinates = [(70+500*(d-days[0])/max(days[-1]-days[0], 1), 170-135*(p["value"]-low)/(high-low)) for d,p in zip(days,points)]
        plot = f'<svg class="ns-line" viewBox="0 0 610 225" role="img" aria-label="{title}">'
        for frac in [0,0.5,1]:
            y = 170-135*frac
            plot += f'<line class="ns-gridline" x1="70" y1="{y}" x2="570" y2="{y}"/><text x="60" y="{y+4}" text-anchor="end">{number(low+(high-low)*frac)}</text>'
        plot += '<polyline class="ns-line-path" points="' + ' '.join(f'{x:.3f},{y:.3f}' for x,y in coordinates) + '"/>'
        for (x,y),p in zip(coordinates,points):
            plot += f'<circle cx="{x:.3f}" cy="{y:.3f}" r="4"><title>{html.escape(p["period"])}: {_value(p)} {html.escape(p["unit"])}</title></circle>'
        plot += f'<text x="70" y="204">{html.escape(points[0]["period"])}</text><text x="570" y="204" text-anchor="end">{html.escape(points[-1]["period"])}</text></svg>'
        plot += '<p class="ns-annotation">' + html.escape(points[0]["unit"]) + ' · Соединены только сохранённые наблюдения; промежуточные значения неизвестны. Шкала Y показана слева.</p>'
    note = '<p class="ns-chart-note">' + html.escape(chart["note"]) + '</p>' if chart["note"] else ''
    return f'<section class="ns-chart ns-chart-{kind}">{header}{plot}{note}{_data_table(points)}</section>'


def comparison_tones(comparisons):
    """Color only a stated scoped criterion; conflicting comparisons stay neutral."""
    votes = {}
    for c in comparisons:
        if c["criterion"] == "none" or c["delta"] == 0:
            continue
        favorable = c["delta"] > 0 if c["criterion"] == "higher" else c["delta"] < 0
        for key,tone in [(c["subject_id"],"ns-favorable" if favorable else "ns-unfavorable"),
                         (c["baseline_id"],"ns-unfavorable" if favorable else "ns-favorable")]:
            votes.setdefault(key,set()).add(tone)
    return {key: next(iter(values)) for key,values in votes.items() if len(values) == 1}


def comparison_text(c):
    noun = "Темп роста" if c["kind"] == "growth" else "Показатель"
    if c["delta"] == 0:
        return f'{c["subject"]} и {c["baseline"]}: значения равны.'
    direction = "выше" if c["delta"] > 0 else "ниже"
    absolute = f'{noun} {c["subject"]} {direction} на {number(abs(c["delta"]))} {c["delta_unit"]}; база сравнения — {c["baseline"]}.'
    if c["relative"] is not None:
        absolute += f' Относительно этой базы {direction} на {number(abs(c["relative"]),1)}%.'
    else:
        absolute += ' Относительное отличие не рассчитано: база неположительная или показатель сменил знак.'
    if c.get("reverse_relative") is not None:
        direction = 'выше' if c['reverse_relative'] > 0 else 'ниже'
        absolute += f' При обратной базе {c["subject"]}: {c["baseline"]} {direction} на {number(abs(c["reverse_relative"]),1)}%.'
    return absolute


def _comparison(c, index):
    a, b = index[c["subject_id"]], index[c["baseline_id"]]
    tone = comparison_tones([c]).get(c["subject_id"], "ns-neutral")
    sign = '+' if c["delta"] > 0 else ''
    relative = (('+' if c["relative"] > 0 else '') + number(c["relative"],1) + '%') if c["relative"] is not None else 'Не определено'
    result = f'<section class="ns-comparison {tone}"><div class="ns-kicker">СРАВНЕНИЕ · {html.escape(a["period"])}</div><h3>{html.escape(c["title"])}</h3>'
    result += f'<p class="ns-comparison-verdict">{html.escape(comparison_text(c))}{citations(c["source_ids"])}</p>'
    result += f'<div class="ns-compare-values"><span><b>{html.escape(c["subject"])}</b>{_value(a)} {html.escape(a["unit"])}</span><span><b>{html.escape(c["baseline"])}</b>{_value(b)} {html.escape(b["unit"])}</span></div>'
    result += f'<div class="ns-compare-deltas"><div><small>{"Разница темпов" if c["kind"] == "growth" else "Абсолютная разница"}</small><strong>{sign}{number(c["delta"])} <span>{html.escape(c["delta_unit"])}</span></strong><p>{_value(a)} − {_value(b)} = {number(c["delta"])} {html.escape(c["delta_unit"])}</p></div><div><small>Относительно базы · {html.escape(c["baseline"])}</small><strong>{relative}</strong><p>'
    result += (f'({_value(a)} − {_value(b)}) / {_value(b)} × 100' if c["relative"] is not None else 'При нулевой или отрицательной базе процентное сравнение вводит в заблуждение.') + '</p></div></div>'
    if c["kind"] == "growth":
        result += '<p class="ns-definition"><b>Что означает рост.</b> (Значение показателя за текущий период / значение за сопоставимый прошлый период − 1) × 100%. Для роста выручки в формулу подставляется выручка. Относительное отличие темпов не определяет соотношение самих выручек.</p>'
    if c["criterion"] != "none":
        criterion = 'выше показатель' if c["criterion"] == "higher" else 'ниже показатель'
        result += f'<p class="ns-compare-key"><span class="ns-key-dot ns-favorable"></span>Преимущество по критерию «{criterion}» <span class="ns-key-dot ns-unfavorable"></span>Отставание по этому критерию. Цвет не является общей оценкой бизнеса.</p>'
    if c["note"]:
        result += '<p class="ns-annotation">' + html.escape(c["note"]) + '</p>'
    return result + '</section>'


def render_block(block, sources):
    index = {m["id"]: m for m in block["metrics"]}
    tones = comparison_tones(block["comparisons"])
    content = '<section class="northstar" aria-label="Показатели и расчёты">'
    content += ''.join(_comparison(c,index) for c in block["comparisons"])
    def card(metric, featured=False):
        note = '<p class="ns-metric-note">' + html.escape(metric["note"]) + '</p>' if metric["note"] else ''
        return f'<section class="ns-metric{" ns-hero" if featured else ""} {tones.get(metric["id"], "")}"><div class="ns-kicker">{"ГЛАВНЫЙ ПОКАЗАТЕЛЬ" if featured else html.escape(metric["period"])}</div><h3>{html.escape(metric["label"])}</h3><div class="ns-metric-value">{_value(metric)}<span>{html.escape(metric["unit"])}</span></div>' + (f'<div class="ns-period">{html.escape(metric["period"])}</div>' if featured else '') + note + '<div class="ns-metric-source">' + ('Рассчитано из данных ' if metric.get("expression") else 'Источник ') + citations(metric["source_ids"]) + '</div></section>'
    if block["hero"] in index or block["cards"]:
        content += f'<div class="ns-metrics" style="--ns-card-count:{max(1,len(block["cards"]))}">'
        if block["hero"] in index:
            content += card(index[block["hero"]], True)
        content += ''.join(card(index[k]) for k in block["cards"]) + '</div>'
    if block["charts"]:
        content += '<div class="ns-charts">' + ''.join(_chart(c,index,tones) for c in block["charts"]) + '</div>'
    calculations = [m for m in block["metrics"] if m.get("expression")]
    if calculations:
        content += '<section class="ns-calculations"><div class="ns-section-head"><span class="ns-kicker">ОТ ИСХОДНЫХ ДАННЫХ К ВЫВОДУ</span><h3>Как получены числа</h3></div><ol class="ns-steps">'
        for metric in calculations:
            inputs = ''.join(f'<span>{html.escape(index[k]["label"])}: <b>{_value(index[k])} {html.escape(index[k]["unit"])}</b>{citations(index[k]["source_ids"])}</span>' for k in metric["input_ids"])
            expression = html.escape(metric["numeric_expression"].replace('*','×').replace('/','÷').replace('-', '−'))
            content += f'<li><div><h4>{html.escape(metric["label"])}</h4><div class="ns-inputs">{inputs}</div><div class="ns-equation">{expression}<span>=</span><strong>{_value(metric)} {html.escape(metric["unit"])}</strong></div></div></li>'
        content += '</ol><p class="ns-annotation">Арифметика пересчитана программой. Смысл показателей и соответствие источникам требуют содержательной проверки.</p></section>'
    unknown = sorted({s for m in block["metrics"] for s in m["source_ids"]
                      if next((x for x in sources if x["id"] == s), {}).get("temporal_status") == "unknown"})
    if unknown:
        content += '<div class="ns-caveat">Дата публикации не установлена для ' + citations(unknown) + '. Доступность этих фактов на исторический срез не подтверждена.</div>'
    if block["issues"]:
        content += '<div class="ns-caveat" role="status">Часть показателей или графиков не показана: данные не прошли проверку структуры, ссылок или расчётов. Подробности — в validation.json.</div>'
    return content + '</section>'


def markdown_with_visuals(report, sources):
    """Readable Markdown export/judge input, with numbers instead of JSON fences."""
    lines, offset = report.splitlines(keepends=True), 0
    output = []
    for token in MarkdownIt().parse(report):
        if token.type != "fence" or token.info.strip() != FENCE:
            continue
        start,end = token.map
        output.extend(lines[offset:start])
        block = validate_block(token.content, sources)
        output.append('\n| Показатель | Период | Значение | Источник |\n|---|---|---:|---|\n')
        for m in block["metrics"]:
            clean = lambda s: str(s).replace('|','/').replace('\n',' ')
            output.append(f'| {clean(m["label"])} | {clean(m["period"])} | {_value(m)} {clean(m["unit"])} | {" ".join("["+s+"]" for s in m["source_ids"])} |\n')
        for m in block["metrics"]:
            if m.get("expression"):
                output.append(f'\nРасчёт «{clean(m["label"])}»: {m["numeric_expression"]} = {_value(m)} {clean(m["unit"])}.\n\n')
        for c in block["comparisons"]:
            output.append('\n' + comparison_text(c) + ' ' + ' '.join('['+s+']' for s in c['source_ids']) + '\n')
            if c["kind"] == "growth":
                output.append('\nТемп роста = (текущее значение / сопоставимое прошлое значение − 1) × 100%. Это относительное сравнение темпов, а не соотношение выручек.\n')
        if block["issues"]:
            output.append('\nЧасть визуальных данных отклонена проверкой; требуется пересмотр.\n')
        offset = end
    output.extend(lines[offset:])
    return ''.join(output)
