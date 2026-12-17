"""Rebuild the dependency study from public observations in the packaged frozen corpus.

Run from the repository root. With --raw, ingest the archived CSV/XML downloads.
Without --raw, read only stored public tables and do not contact the network.
"""
import argparse
import csv
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from hashlib import sha256
import xml.etree.ElementTree as ET
import json

parser = argparse.ArgumentParser()
parser.add_argument("--raw", type=Path)
parser.add_argument("--write", action="store_true")
args = parser.parse_args()
root = Path("data")
target = root / "dependency12.corpus.json"
read = lambda p: json.loads(Path(p).read_bytes())
stamp = "2026-12-17T00:23:00+00:00"
scope = {}
questions, docs, gold, traces = [], [], [], {}
if args.raw:
    sources = read(args.raw / "manifest.json")
    hold = read(root / "defense_holdout.corpus.json")["documents"]
    rev = read(root / "review_holdout.corpus.json")["documents"]
    retail = read("runs/recheck-20261217/corpora/challenge-market-returns-20261211.json")["documents"]
else:
    frozen = read(target)

def dt(s):
    return datetime.fromisoformat(s)

def pct(a,b):
    return (b/a-1)*100

def next_day(curve, d, offset):
    return list(curve)[list(curve).index(d)+offset]

def fx_at(curve, d):
    return curve[max(k for k in curve if k<=d)]

def peak(values):
    assert len([x for x in values.values() if x == max(values.values())]) == 1
    return max(values,key=values.get)

def begin(name,en=False):
    global label, lang, local
    label, lang, local = name, "en" if en else "ru", []
    code = f"D{len(questions)+1:02d}"
    if not args.raw:
        local.extend(frozen["documents"][i] for i in frozen["task_index"][code]["document_indices"])

def article(category,*indices):
    if args.raw:
        group={"retail":retail,"hold":hold,"rev":rev}[category]
        for idx in indices:
            doc=dict(group[idx])
            doc["text"] = doc["title"] + " · " + doc["published_at"] + "\n" + doc["text"]
            local.append(doc)

tickers={"X5":"Икс 5","MGNT":"Магнит","GAZP":"Газпром","LKOH":"Лукойл","SBER":"Сбербанк","OZON":"Озон"}
dates={"DGS3MO":"US three-month Treasury constant maturity yield %","DGS10":"Treasury 10-year US yield %","DGS2":"Treasury 2-year US yield %",
       "VIXCLS":"CBOE VIX close points","SP500":"S&P 500 index close points",
       "NASDAQCOM":"NASDAQ Composite index close points","EFFR":"effective federal funds rate %",
       "SOFR":"secured overnight financing rate %","DCOILWTICO":"Cushing WTI spot USD per barrel",
       "DCOILBRENTEU":"Europe Brent spot USD per barrel","DEXUSEU":"USD per euro exchange rate"}
def series(key,lo,hi,field="close"):
    if not args.raw:
        s=next(x for x in local if x.get("series")==key)
        return {line.split()[0]:D(line.split()[1 if field=="close" else 2]) for line in s["text"].splitlines()[1:]}
    ru=key in tickers
    fx=key in ("USD","EUR","CNY")
    name=key+lo[:4]+".xml" if fx else key+".csv"
    raw=(args.raw/name).read_bytes()
    meta=sources[name]
    assert sha256(raw).hexdigest()==meta["sha256"]
    url=meta["url"]
    if fx:
        assert lo[:4]==hi[:4]
        title="Банк России ЦБ РФ официальный курс "+key+"/RUB за 1 единицу, дата действия"
        values={datetime.strptime(r.get("Date"),"%d.%m.%Y").date().isoformat():(D(r.findtext("Value").replace(",","."))/D(r.findtext("Nominal")),)
                for r in ET.fromstring(raw)}
    elif ru:
        title=f"MOEX TQBR REGULAR {key} {tickers[key]} · архив moex-candles · дата МСК, закрытие RUB, объём шт."
        values={r["datetime_msk"][:10]:(D(r["close"]),D(r["volume"])) for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()) if r["session"]=="REGULAR"}
    else:
        title="FRED "+key+" · "+dates[key]
        values={r["observation_date"]:(D(r[key]),) for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()) if r[key] and r[key]!="."}
    sub={k:values[k] for k in sorted(values) if lo<=k<=hi}
    assert sub and len(sub)>2
    lines=[title]+[day+" "+" ".join(str(v) for v in data) for day,data in sub.items()]
    title=title+" "+lo+" – "+hi
    local.append(dict(title=title,series=key,url=url,text="\n".join(lines),observation_end=max(sub),retrieved_at=stamp,
                      raw_sha256=meta["sha256"],raw_bytes=len(raw),retrieval_level="snapshot",
                      summary_method="Dated historical rows, original units; no forward filling or computed targets."))
    return {k:v[0 if field=="close" else 1]for k,v in sub.items()}

def end(question,chain,values,inputs):
    code=f"D{len(questions)+1:02d}"
    common=(" Use the archived document tables via search/read, including prices and FX. Cite [S#] per step, show selected dates, inputs and formulas. Work with unrounded inputs, report at least two decimals. Treat associations as descriptive." if lang=="en" else
            " Таблицы котировок и курсов есть в архиве через search/read. Покажи даты, исходные величины и формулы, дай ссылки [S#] на каждом шаге. Не округляй до конца, итог дай минимум с двумя знаками. Связь событий не доказывает причину.")
    questions.append(dict(id=code,title=label,question=question+common,as_of="2026-12-17T04:00:00+03:00",answer_language=lang,
        answer_format=("Concise research report in English, up to 350 words, no charts. Cite registered sources [S#] for each stage and distinguish raw data from calculations." if lang=="en" else "До 350 слов. Краткий разбор без графиков. Для каждого этапа укажи ссылки на зарегистрированные источники [S#], отдели данные от расчётов."),
        difficulty=lang,cluster=code))
    checks=[dict(target=k,value=float(v),unit=u,absolute_tolerance=tol)for k,v,u,tol in values]
    gold.append(dict(id=code,gold_status="recomputed_frozen_rows",required_facts=chain,
                     numeric_checks=checks,critical_errors=["Wrong selection, date, convention or unit, unsupported conclusion."],
                     citation_policy="Accept the supplied archived historical rows and curated official extracts as evidence. Any valid registered IDs. Require citations supporting the selection and the downstream data. Do not infer missing outputs.",
                     reference_sources=[s["url"] for s in local]))
    traces[code]=dict(selection=chain,inputs=inputs,values=checks)
    scope[code]=dict(document_indices=list(range(len(docs),len(docs)+len(local))),structured_indices=[])
    assert len({s["url"] for s in local})==len(local)
    docs.extend(local)
    print(code,chain[0][:61],len(local),[round(float(v[1]),3) for v in values])

def pc(k,x):return(k,x,"percent",0.025)
def pp(k,x):return(k,x,"percentage points",0.025)
def bp(k,x):return(k,x,"basis points",0.055)
def absolute(k,x,u):return(k,x,u,0.015)

begin("Дивидендный разрыв у лидера роста выручки")
article("retail",0,3,10,17)
quotes={k:series(k,"2025-07-01","2025-07-28")for k in ("X5","MGNT")}
growth={"X5":pct(D("3145859"),D("3908047")),"MGNT":pct(D("2544688774"),D("3043433503"))}
sel=peak(growth)
assert sel=="X5"
d="2025-07-09";q=quotes[sel];a=q[next_day(q,d,-1)];b=q[d];div=D(648)
end("Кто быстрее нарастил общую выручку в 2024 к 2023 году — X5 или Магнит? Для лидера найди экс-дату итогового дивиденда за 2024 год. От закрытия предыдущей сессии до закрытия экс-даты посчитай ценовую и полную доходности, прибавляя дивиденд без налога к конечной цене. Перекрыл ли дивиденд изменение цены?",
    [f"{sel}, {d}, gross dividend RUB 648; previous session {next_day(q,d,-1)}.",f"Use consolidated revenue. Gross return positive = {b+div>a}."],
    [pc("X5_revenue_growth",growth["X5"]),pc("MGNT_revenue_growth",growth["MGNT"]),pc("price_return",pct(a,b)),pc("gross_return",pct(a,b+div))],
    [a,b,div])

begin("Самая резкая просадка Ozon и валютный эффект")
oq=series("OZON","2026-07-01","2026-07-31")
sber=series("SBER","2026-07-01","2026-07-31")
us=series("USD","2026-06-26","2026-07-31")
changes={b:pct(oq[a],oq[b])for a,b in zip(oq,list(oq)[1:])}
d=min(changes,key=changes.get);prev=next_day(oq,d,-1)
fx=lambda day:fx_at(us,day)
end("Найди самое сильное однодневное процентное падение OZON в июле 2026 по закрытиям REGULAR, обе сессии в июле. На той же паре дат вычисли опережение OZON относительно SBER в п.п., затем доходность OZON в USD, используя действующий курс ЦБ РФ в рублях за доллар на каждую дату. При отсутствии новой публикации бери последний действующий курс. Как пересчёт повлиял на размер снижения?",
    [f"OZON {prev} to {d}; RUB/USD {fx(prev)} and {fx(d)}.","Compare close-to-close price returns, no dividends, no claim about a named buyer."],
    [pc("OZON_RUB",changes[d]),pp("OZON_minus_SBER",changes[d]-pct(sber[prev],sber[d])),pc("OZON_USD",pct(oq[prev]/fx(prev),oq[d]/fx(d)))],
    [oq[prev],oq[d],sber[prev],sber[d],fx(prev),fx(d)])

begin("Банк России и реакция двух отраслей")
article("hold",6,7,8,9)
ss=series("SBER","2024-07-19","2024-10-31")
oil=series("LKOH","2024-07-19","2024-10-31")
d="2024-10-25";prev=next_day(ss,d,-1);last="2024-10-28"
end("Сопоставь середины диапазонов прогноза Банка России средней ключевой ставки на 2025 год в июле и октябре 2024. Найди заседание с более высокой серединой. От закрытия накануне этого решения до закрытия даты вступления новой ставки в силу сравни SBER и LKOH по REGULAR без дивидендов. Дай сдвиг середины в п.п., обе доходности и разность SBER минус LKOH в п.п. Не путай объявление и вступление в силу.",
    ["Midpoints 15 and 18.5. October decision 2024-10-25, from 2024-10-24 to effective 2024-10-28.","Use prices without dividends."],
    [pp("forecast_midpoint_shift",D("3.5")),pc("SBER",pct(ss[prev],ss[last])),pc("LKOH",pct(oil[prev],oil[last])),pp("SBER_minus_LKOH",pct(ss[prev],ss[last])-pct(oil[prev],oil[last]))],
    [ss[prev],ss[last],oil[prev],oil[last]])

begin("Валютный риск после изменения порядка расчёта курса")
article("rev",11,12)
f={k:series(k,"2024-06-01","2024-06-30")for k in ("USD","EUR","CNY")}
a,b="2024-06-13","2024-06-14"
delta={k:pct(fx_at(s,a),s[b])for k,s in f.items()}
cur=peak({k:abs(v)for k,v in delta.items()});s=f[cur];d=list(s)[-1];lots=D("10000000")/s[b]
end("С какой даты в июне 2024 Банк России перешёл к новому порядку установления официальных курсов доллара и евро? Сравни дату перехода и следующий календарный день (при отсутствии записи используй последний курс на эту дату или ранее) по курсам USD, EUR и CNY в рублях за единицу. Выбери валюту с наибольшим абсолютным процентным движением. Во второй день импортёр зарезервировал 10 млн рублей под обязательство в этой валюте. Скольким валютным единицам это соответствует и каков дефицит или излишек резерва по последней июньской записи ЦБ? Приведи процентное изменение выбранной валюты со знаком и изменение стоимости в рублях со знаком, плюс означает дефицит.",
    [f"{cur} selected by absolute return; use {a}, {b} and {d}.","Use signed return of winner and signed cost change, no actual transaction assumption."],
    [pc("largest_mover_signed_return",delta[cur]),absolute("exposure_units",lots,cur),absolute("RUB_change",lots*s[d]-D("10000000"),"RUB")],
    [fx_at(s,a),s[b],s[d]])

begin("Аномальный оборот нефтегазовых акций")
vols={k:series(k,"2025-05-05","2025-05-30","volume")for k in ("LKOH","GAZP")}
def close(k):
    item=next(s for s in local if s.get("series")==k)
    return {r.split()[0]:D(r.split()[1]) for r in item["text"].splitlines()[1:]}
candidates={k:{day:v[day]/v[next_day(v,day,-1)]for day in list(v)[1:] if "2025-05-12"<=day<="2025-05-21"}for k,v in vols.items()}
best={k:max(c.values())for k,c in candidates.items()}
k=peak(best);d=peak(candidates[k]);other=next(x for x in vols if x!=k)
a=close(k);b=close(other);last=next_day(a,d,3)
end("В какой из акций LKOH и GAZP с 12 по 21 мая 2025 включительно произошёл самый большой скачок дневного объёма в штуках относительно предыдущей сессии REGULAR? Критерий — отношение V(t)/V(t−1). Найди единую пару тикер–дата для обеих бумаг, укажи оба максимальных множителя. От закрытия выбранной даты до закрытия третьей следующей сессии посчитай ценовую доходность лидера и его преимущество над второй бумагой в п.п.",
    [f"{k} selected at {d}, measure to {last}.","Volume is in shares, no inference that turnover caused a price move."],
    [absolute(t+"_volume_multiple",best[t],"times")for t in vols]+[pc("selected_price_return",pct(a[d],a[last])),pp("selected_minus_other",pct(a[d],a[last])-pct(b[d],b[last]))],
    [vols[k][next_day(vols[k],d,-1)],vols[k][d],a[d],a[last],b[d],b[last]])

begin("Конвертация выручки в акции, риск смены валюты")
equities={k:series(k,"2025-10-01","2025-10-31")for k in ("X5","MGNT","SBER")}
us=series("USD","2025-09-28","2025-10-31");cn=series("CNY","2025-09-28","2025-10-31")
a,b="2025-10-01","2025-10-15"
rank={k:pct(t[a],t[b]) for k,t in equities.items()}
k=peak(rank);s=equities[k]
bottom=min((date for date in s if date>b),key=s.get)
ret=lambda f:pct(s[b]/fx_at(f,b),s[bottom]/fx_at(f,bottom))
end("Из X5, MGNT, SBER выбери лидера по ценовой доходности с закрытия 1 октября до закрытия 15 октября 2025. Для этой бумаги найди минимум закрытия REGULAR с 16 по 31 октября. На интервале от 15 октября до этого минимума рассчитай доходность в долларах и юанях по действующим официальным курсам Банка России (на дату либо последний доступный ранее). Дай обе доходности и их разность USD минус CNY в п.п., а также доходности всех трёх акций на этапе отбора.",
    [f"{k} selected, interval {b} to {bottom}.","Convert RUB close by dividing by RUB per currency unit."],
    [pc(t+"_selection",v)for t,v in rank.items()]+[pc("USD_followup",ret(us)),pc("CNY_followup",ret(cn)),pp("USD_minus_CNY",ret(us)-ret(cn))],
    [s[b],s[bottom],fx_at(us,b),fx_at(us,bottom),fx_at(cn,b),fx_at(cn,bottom)])

begin("FOMC, Treasury curve and equity volatility",True)
article("hold",12)
u=series("DGS2","2024-09-03","2024-09-30")
v=series("DGS10","2024-09-03","2024-09-30")
ix=series("SP500","2024-09-03","2024-09-30")
vx=series("VIXCLS","2024-09-03","2024-09-30")
start="2024-09-18"
curve={d:(v[d]-u[d])*100 for d in v if d>start and d in u}
d=peak(curve);a=next_day(ix,d,-1)
end("Identify the date of the September 2024 FOMC target range decision. Among observations strictly after the decision through that month-end, find the widest signed US 10-year minus 2-year Treasury yield spread (DGS10 minus DGS2). On that date measure the one-session S&P 500 price return and the change in the VIX close in index points against the preceding joint trading day. Give both yields, spread in bp, both equity-market changes and the dates used.",
    [f"FOMC {start}; peak spread {d}, previous {a}.","Signed spread. VIX is a point change."],
    [pc("ten_year_yield",v[d]),pc("two_year_yield",u[d]),bp("spread",curve[d]),pc("SP500_return",pct(ix[a],ix[d])),absolute("VIX_change",vx[d]-vx[a],"index points")],
    [v[d],u[d],ix[a],ix[d],vx[a],vx[d]])

begin("Fed emergency lending, funding and bank stress",True)
article("rev",0,1,2)
so=series("SOFR","2023-03-09","2023-03-31");eff=series("EFFR","2023-03-09","2023-03-31")
nq=series("NASDAQCOM","2023-03-09","2023-03-31");sp=series("SP500","2023-03-09","2023-03-31")
day="2023-03-22";last=next_day(nq,day,5)
end("Which of the two Wednesday balances, March 15 and 22, 2023, first shows BTFP outstanding above USD 50 billion in the Fed's H.4.1? Verify using both Wednesday balances, not weekly averages. On that observation date calculate SOFR minus EFFR in bp. From that day's close to the fifth following US trading close, how much did the Nasdaq Composite outperform the S&P 500, in percentage points? Include both index returns and the terminal date. This is an ex post comparison, not a release-day strategy.",
    [f"{day}; Wednesday USD 11,943m and 53,669m. Terminal {last}.","SOFR and EFFR on observation date."],
    [bp("SOFR_minus_EFFR",100*(so[day]-eff[day])),pc("Nasdaq_return",pct(nq[day],nq[last])),pc("SP500_return",pct(sp[day],sp[last])),pp("Nasdaq_minus_SP500",pct(nq[day],nq[last])-pct(sp[day],sp[last]))],
    [so[day],eff[day],nq[day],nq[last],sp[day],sp[last]])

begin("Negative WTI, spot basis and implied volatility",True)
article("rev",3)
wt=series("DCOILWTICO","2020-04-01","2020-04-30");br=series("DCOILBRENTEU","2020-04-01","2020-04-30")
vx=series("VIXCLS","2020-04-01","2020-04-30")
dif={d:br[d]-wt[d]for d in wt if d in br}
d=peak(dif);b=next_day(dif,d,1)
assert d=="2020-04-20"
end("For April 2020 find the largest signed Europe Brent spot minus Cushing WTI spot gap on a date with both quotes. What was the spread in USD/bbl that day and how much did it change at the next joint observation? On the selected day compute the May NYMEX WTI contract settlement minus cash WTI in USD/bbl using the CFTC account. Find the change in the VIX close in points over the same pair of dates. Explain the difference between the contract and spot.",
    [f"Pick {d}, then {b}. Contract settlement -37.63 USD/bbl, distinct from physical spot.","All changes are signed second minus first."],
    [absolute("spot_gap",dif[d],"USD/bbl"),absolute("change_gap",dif[b]-dif[d],"USD/bbl"),absolute("future_minus_spot",D("-37.63")-wt[d],"USD/bbl"),absolute("VIX_change",vx[b]-vx[d],"index points")],
    [wt[d],br[d],wt[b],br[b],vx[d],vx[b]])

begin("First Republic, comparable deposits and replacement funding",True)
article("hold",3,4,5)
so=series("SOFR","2023-04-03","2023-05-03");eff=series("EFFR","2023-04-03","2023-05-03")
a,b="2023-04-13","2023-04-28"
dates_used=[d for d in so if a<=d<=b and d in eff]
d=peak({dt:(so[dt]-eff[dt],dt)for dt in dates_used})
balance=D("103.9")-D("92.4")
end("Use the FDIC April 2023 First Republic deposit snapshot and JPMorgan's later April PRE-transaction estimate. Find their dates and the fall in deposits (positive USD bn). Do not subtract a post-consolidation balance. Over the inclusive interval pick the latest business day tied for the largest signed SOFR minus EFFR spread. On that selected day, estimate one day's replacement interest on the deposit difference at SOFR in USD thousands using simple ACT/360. Give the spread in bp and SOFR in percent. Explain why this is a scenario rather than realized expense.",
    [f"{a} USD 103.9bn to {b} USD 92.4bn; use {d} including ties.","Closing deposits exclude the JPM deposit. A hypothetical cost only."],
    [absolute("deposit_fall",balance,"USD billion"),bp("max_spread",100*(so[d]-eff[d])),pc("SOFR_rate",so[d]),absolute("daily_cost",balance*D(1000000)*so[d]/36000,"USD thousand")],
    [so[d],eff[d],a,b,d])

begin("Retail free cash flow and Treasury carry",True)
article("hold",14,15)
bills=series("DGS3MO","2025-01-17","2025-09-05")
change={"Walmart":(36443-23783)-(35726-20606),"Costco":(13335-5498)-(11339-4710)}
k=min(change,key=change.get)
d={"Walmart":"2025-01-31","Costco":"2025-08-31"}[k]
rate=fx_at(bills,d)
end("Reconstruct FY2025 minus FY2024 free cash flow in USD millions for Walmart and Costco, defined as operating cash flow less cash paid for property and equipment. Select the company with the greater deterioration. At its FY2025 year-end find the latest US three-month constant-maturity Treasury yield (DGS3MO) on or before that date. As a sensitivity, compute 90 days of simple interest on the absolute adverse FCF change using that yield and ACT/360, USD millions. Give both FCF changes, issuer, fiscal year-end, yield and interest.",
    [f"Selected {k}, fiscal year ended {d}. This is a scenario.","Use fiscal report cash flows and DGS3MO, not a discount bill rate."],
    [absolute(c+"_signed_change",v,"USD million")for c,v in change.items()]+[pc("three_month_yield",rate),absolute("interest_90d",abs(change[k])*rate/400,"USD million")],
    [change[k],rate])

begin("ECB rate corridor and unhedged equity returns",True)
article("rev",6,7,8)
eu=series("DEXUSEU","2024-06-03","2024-09-30");us=series("SP500","2024-06-03","2024-09-30")
a="2024-06-12";b="2024-09-18"
dollar=pct(us[a],us[b]);euro=pct(us[a]/eu[a],us[b]/eu[b])
end("From ECB releases identify the June and September 2024 effective dates of the new deposit facility and main refinancing rates. Find how many bp the MRO minus deposit corridor narrowed between them. Over exactly those two effective dates compute the S&P 500 price return for a USD investor and an unhedged EUR investor using DEXUSEU in USD per EUR, then give EUR return minus USD return in percentage points. Do not substitute the announcement dates or assert causation.",
    [f"Effective {a} to {b}. Gap 50 bp to 15 bp, narrowed by 35 bp.","Divide USD price by USD per EUR. Price-only returns."],
    [bp("narrowing_positive",35),pc("USD_return",dollar),pc("EUR_return",euro),pp("EUR_minus_USD",euro-dollar)],
    [us[a],us[b],eu[a],eu[b]])

dataset=dict(schema=1,dataset="dependency",created_at=stamp,task_ids=list(scope),task_index=scope,
             documents=docs,structured_records=[],collection_errors=[])
dump=lambda x:json.dumps(x,ensure_ascii=False,default=str)
formatted=lambda x:"".join(dump(v)+"\n"for v in x)
for path,text in [(target,dump(dataset)+"\n"),(root/"dependency12.questions.jsonl",formatted(questions)),
        (Path("private/dependency12.gold.jsonl"),formatted(gold)),(Path("private/dependency12.audit.json"),dump(traces)+"\n")]:
    if args.write:
        path.write_text(text,encoding="utf8")
    else:
        assert path.read_text(encoding="utf8")==text,path
print("Verified",len(questions),"tasks",len(docs),"document assignments",sum(len(g["numeric_checks"])for g in gold),"numeric targets")
