"use strict";
const $=id=>document.getElementById(id);
const state={view:"research",run:null,currentRun:null,runSelection:0,runDone:false,after:0,events:[],sources:[],articleKey:null,health:null,catalog:{tasks:{},corpora:[]},runs:[],jobs:[],batches:[],diagnostics:[],polling:false,batch:null};
const labels={completed:"Готово",partial:"Отчёт неполон",failed:"Ошибка",running:"В работе",queued:"В очереди",interrupted:"Прервано",cancelled:"Остановлено",not_evaluated:"Не оценено",passed:"Автооценка пройдена"};
const modeLabels={workflow:"Workflow",single:"Single",mas:"MAS fixed",coordinated:"Blackboard"};
const ablationLabels={"planner":"Планирование","planner-no-dependencies":"План без зависимостей","no-delegation":"Без делегирования","no-events":"Без исследователя событий","no-messages":"Без записок","no-verification":"Без независимой рецензии","team-review":"Рецензия после делегирования","no-checked-calculations":"Без проверяемого расчёта","thinking-writer":"Thinking при сборке","review-3600":"Рецензия до 3 600 токенов","legacy-review-fallback":"Старая обработка обрыва, 2 400 токенов","legacy-review-fallback-3600":"Старая обработка обрыва, 3 600 токенов"};
function modeText(value){const [mode,ablation]=String(value||"").split("/");return [modeLabels[mode]||mode,ablationLabels[ablation]||ablation].filter(Boolean).join(" · ")}
function httpLink(value){try{const url=new URL(value);return ["https:","http:"].includes(url.protocol)&&!url.username&&!url.password?url.href:null}catch{return null}}
function moscowDate(value){
 const date=new Date(value);
 if(!value||Number.isNaN(date.valueOf()))return "";
 const parts=Object.fromEntries(new Intl.DateTimeFormat("en",{timeZone:"Europe/Moscow",year:"numeric",month:"2-digit",day:"2-digit"}).formatToParts(date).map(p=>[p.type,p.value]));
 return [parts.year,parts.month,parts.day].join("-");
}
const families={RF01:"Ключевая ставка",RF02:"Валюта и номинал",RF03:"Цена акции Сбера",RF04:"Акция и индекс",RF05:"Годовая отчётность",RF06:"Сравнение компаний",RF07:"Владение бизнесом",RF08:"Статус дивидендов",RF09:"Финансовые новости",RF10:"Облигации и НКД",RF11:"Событие и цена",RF12:"Проверка предпосылки"};
const levels={structured_api:"Числовые данные",full_page:"Извлечённая страница",extracted_pdf:"Извлечённый PDF",search_summary:"Поисковая выдержка",curated_primary_facts:"Сводка первичных фактов",official_search_excerpt:"Выдержка официального сайта",snapshot:"Сохранённый источник"};
function node(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n}
function icon(name){const svg=document.createElementNS("http://www.w3.org/2000/svg","svg"),use=document.createElementNS("http://www.w3.org/2000/svg","use");use.setAttribute("href","#i-"+name);svg.append(use);return svg}
function empty(text){return node("div",text,"empty")}
function fmt(value,digits=0){return value==null?"—":Number(value).toLocaleString("ru-RU",{maximumFractionDigits:digits,minimumFractionDigits:digits})}
function money(value){return value==null?"неизвестно":"$"+Number(value).toFixed(5)}
function pct(value){return value==null?"—":fmt(value*100,1)+"%"}
function dateText(value){return value?new Date(value).toLocaleDateString("ru-RU",{day:"numeric",month:"short",year:"numeric",timeZone:"Europe/Moscow"}):"Дата не установлена"}
function timeText(value){return new Date(value).toLocaleTimeString("ru-RU",{hour12:false,timeZone:"Europe/Moscow"})}
function domain(url){try{return new URL(url).hostname.replace(/^www\./,"")}catch{return url}}
function toast(text){$("toast").textContent=text;$("toast").hidden=false;clearTimeout(toast.timer);toast.timer=setTimeout(()=>$("toast").hidden=true,6000)}
async function api(path,body){
 const response=await fetch(path,body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
 if(!response.headers.get("Content-Type")?.includes("application/json"))throw new Error("Сервер вернул неожиданный формат ответа");
 const data=await response.json();
 if(!response.ok){const error=new Error(data.error||"Ошибка "+response.status);error.status=response.status;throw error}
 return data;
}
function renderConnection(ok){$("connectionText").textContent=ok?"Сервер доступен":"Нет соединения";$("connectionDot").classList.toggle("bad",!ok)}
function switchView(view){if(state.view!==view)document.querySelector(".app").scrollTop=0;state.view=view;for(const name of ["research","bench","diagnostics"])$(name+"View").hidden=name!==view;for(const n of document.querySelectorAll("[data-view]"))n.classList.toggle("active",n.dataset.view===view);$("pageLabel").textContent={research:"Исследования",bench:"Сравнения",diagnostics:"Диагностика"}[view];$("sidebar").classList.remove("open");if(view==="diagnostics")loadDiagnostics().catch(e=>toast(e.message))}
async function route(){
 const hash=location.hash.slice(1), target=/^(run|chat)=(.+)$/.exec(hash);
 if(target){
  switchView("research");
  await selectRun(decodeURIComponent(target[2]),target[1]==="chat"&&state.health?.research_chat?"chat":"article");
 }else{
  const view=["bench","diagnostics"].includes(hash)?hash:"research";
  switchView(view);
  if(view==="research"&&!state.run){$("welcome").hidden=false;$("runWorkspace").hidden=true}
 }
}
for(const b of document.querySelectorAll("[data-view]"))b.onclick=()=>location.hash=b.dataset.view;
window.addEventListener("hashchange",()=>route().catch(e=>toast(e.message)));
$("menu").onclick=()=>$("sidebar").classList.toggle("open");
$("closeSidebar").onclick=()=>$("sidebar").classList.remove("open");document.addEventListener("keydown",e=>{if(e.key==="Escape")$("sidebar").classList.remove("open")});document.addEventListener("pointerdown",e=>{if(!$("sidebar").contains(e.target)&&!$("menu").contains(e.target))$("sidebar").classList.remove("open")});
$("theme").onclick=()=>{document.body.classList.toggle("dark");localStorage.setItem("finmas-theme",document.body.classList.contains("dark")?"dark":"light")};
if(localStorage.getItem("finmas-theme")==="dark")document.body.classList.add("dark");
function fillResearchCorpora(selected="live",missing=false){
 const select=$("researchCorpus");
 select.replaceChildren();
 if(missing){const placeholder=node("option","Выберите источник: прежний корпус недоступен");placeholder.value="";placeholder.disabled=true;select.append(placeholder)}
 const live=node("option","Живой поиск");live.value="live";select.append(live);
 for(const corpus of state.catalog.corpora){const option=node("option",corpus.name+" · "+corpus.documents+" ист.");option.value=corpus.id;select.append(option)}
 select.value=missing?"":([...select.options].some(o=>o.value===selected)?selected:"live");
}
function researchMode(variant=""){
 const mode=$("mode").value,select=$("researchAblation");
 const options=state.catalog.ablations?.[mode]||[];
 const base=node("option","Стандартная");base.value="";select.replaceChildren(base);
 for(const key of options){const option=node("option",ablationLabels[key]||key);option.value=key;select.append(option)}
 select.value=options.includes(variant)?variant:"";
 $("researchAblationLabel").hidden=!options.length;
 $("composerMode").textContent=modeText(mode);
}
$("mode").onchange=()=>researchMode();
function setPresetCutoff(preset){
 state.savedCutoff=preset?.as_of||null;
 state.savedCutoffDate=moscowDate(state.savedCutoff);
 $("asof").value=state.savedCutoffDate;
}
function openNew(question="",preset=null){
 $("question").value=question;
 $("formerror").textContent="";
 $("examples").value=preset?.id||"";
 setPresetCutoff(preset);
 $("language").value=preset?.answer_language||$("language").value;
 if(preset?.mode)$("mode").value=preset.mode;
 researchMode(preset?.ablation||"");
 const previous=preset?.retrieval==="frozen"?state.catalog.corpora.find(c=>
  preset.corpus_sha256?c.sha256===preset.corpus_sha256:c.id===preset.corpus_id):null;
 fillResearchCorpora(previous?.id||"live",preset?.retrieval==="frozen"&&!previous);
 if(preset?.retrieval==="frozen"&&!previous)$("formerror").textContent="Прежний корпус не найден. Выберите источник перед новым запуском.";
 if(!$("newDialog").open)$("newDialog").showModal();
 $("question").focus();
}
$("asof").oninput=()=>{state.savedCutoff=null};
$("new").onclick=()=>openNew();$("closeDialog").onclick=()=>$("newDialog").close();
document.addEventListener("keydown",event=>{if(event.key.toLowerCase()==="n"&&!event.ctrlKey&&!event.metaKey&&!["INPUT","TEXTAREA","SELECT"].includes(document.activeElement.tagName)&&!$("newDialog").open){event.preventDefault();openNew()}});
$("welcomeOptions").onclick=()=>openNew($("welcomeQuestion").value);
$("welcomeForm").onsubmit=event=>{event.preventDefault();const q=$("welcomeQuestion").value.trim();if(q){openNew(q);$("newForm").requestSubmit()}else $("welcomeQuestion").focus()};
$("examples").onchange=()=>{const example=(state.catalog.tasks.rf12||[]).find(t=>t.id===$("examples").value);if(example){$("question").value=example.question;setPresetCutoff(example);$("language").value=example.answer_language||"ru"}};
$("newForm").onsubmit=async event=>{
 event.preventDefault();
 if($("start").disabled)return;
 $("start").disabled=true;
 $("formerror").textContent="";
 try{
  const date=$("asof").value;
  const body={question:$("question").value.trim(),mode:$("mode").value,language:$("language").value,corpus:$("researchCorpus").value};
  if(!body.question)throw new Error("Введите вопрос исследования");
  if(!body.corpus)throw new Error("Выберите источник для нового запуска");
  if($("researchAblation").value)body.ablation=$("researchAblation").value;
  if(date)body.as_of=state.savedCutoff&&date===state.savedCutoffDate?state.savedCutoff:date+"T23:59:59+03:00";
  const result=await api("/api/runs",body);
  $("newDialog").close();
  location.hash="run="+result.run_id;
  await refresh();
 }catch(e){$("formerror").textContent=e.message}
 finally{$("start").disabled=false}
};
function renderHistory(){const filter=$("historyFilter").value.toLowerCase();const runs=state.runs.filter(r=>(r.question||"").toLowerCase().includes(filter));const signature=JSON.stringify([state.run,runs.map(r=>[r.run_id,r.question,r.mode,r.state,r.display_state,r.is_recorded,r.task_id,r.repeat])]);if(state.historySignature===signature)return;state.historySignature=signature;$("history").replaceChildren();for(const r of runs){const b=node("button",undefined,"history-item"+(r.run_id===state.run?" selected":""));b.append(node("div",r.is_recorded?"Записанный пример · ставка ЦБ":r.question,"history-title"));const meta=node("div",undefined,"history-meta");meta.append(node("span",r.is_recorded?"Пример v0.3":modeLabels[r.mode]||r.kind||""),node("span","·"),node("span",labels[r.display_state||r.state]||r.state));b.append(meta);if(r.task_id)meta.append(node("span",r.task_id+(r.repeat?" · повтор "+r.repeat:"")));b.title=(r.question||"")+" · "+timeText(r.created_at);b.setAttribute("aria-current",r.run_id===state.run?"page":"false");b.dataset.run=r.run_id;b.onclick=()=>location.hash="run="+r.run_id;$("history").append(b)}if(!runs.length)$("history").append(node("div",filter?"Ничего не найдено":"Исследования появятся здесь","history-empty"));$("openRecorded").hidden=!state.runs.some(r=>r.is_recorded)}
$("historyFilter").oninput=renderHistory;$("openRecorded").onclick=()=>location.hash="run=example-single";
async function loadCatalog(){
 state.catalog=await api("/api/catalog");
 const examples=state.catalog.tasks.rf12||[];
 const selected=$("examples").value;
 const option=node("option","Выбрать пример RF12…");option.value="";$("examples").replaceChildren(option);
 for(const task of examples){const item=node("option",task.id+" · "+families[task.id]);item.value=task.id;$("examples").append(item)}
 $("examples").value=examples.some(task=>task.id===selected)?selected:"";
 $("welcomeExamples").replaceChildren();
 for(const [id,category,title] of [["RF03","Рынок","Как изменилась цена акции Сбера?"],["RF06","Компании","У кого быстрее росла выручка: X5 или Магнит?"],["RF12","Проверка фактов","Действительно ли ЦБ снизил ставку 25 апреля?"]]){
  const task=examples.find(t=>t.id===id);
  if(!task)continue;
  const button=node("button",undefined,"example-card");button.append(node("small",category),node("span",title));
  button.onclick=()=>openNew(task.question,task);$("welcomeExamples").append(button);
 }
 const current=$("researchCorpus").value;
 fillResearchCorpora(current,current==="");
 researchMode($("researchAblation").value);
 renderBenchTasks();
 renderCorpora();
}
async function selectRun(id,initialTab="article"){
 if(state.run===id&&state.currentRun){setTab(initialTab);return}
 state.chat={loading:false,sending:false,articles:new Map()};
 $("chatContext").replaceChildren();
 $("chatTurns").replaceChildren();
 $("chatQuestion").value="";
 $("chatError").textContent="";
 renderChatComposer();
 state.run=id;
 state.currentRun=null;
 state.runSelection++;
 state.runDone=false;
 state.after=0;
 state.events=[];
 state.sources=[];
 state.cited=new Set();
 state.articleKey=null;
 document.querySelector(".app").scrollTop=0;
 for(const name of ["metricsPanel","toc","download","exportHtml"])$(name).hidden=true;
 $("repeatRun").disabled=true;
 $("welcome").hidden=true;
 $("runWorkspace").hidden=false;
 for(const name of ["runKind","runStatus","runNotices","events","sourcesList","toc","coordinationPlan"])$(name).replaceChildren();
 $("runQuestion").textContent="";
 $("sourceCount").textContent="0";
 $("eventCount").textContent="0";
 $("sourcesHint").textContent="";
 $("article").replaceChildren(node("div","Загружается исследование…","article-loading"));
 closeSource();
 renderHistory();
 setTab(initialTab);
 await pollSelectedRun();
}
async function pollSelectedRun(){
 const selection=state.runSelection;
 try{await updateRun()}
 catch(error){
  if(selection!==state.runSelection)return;
  if(error.status===404){
   state.runDone=true;
   $("article").replaceChildren(node("div","Запуск не найден. Выберите исследование в истории.","notice"));
  }else{
   if(!state.currentRun)$("article").replaceChildren(node("div","Не удалось загрузить исследование. Повторяем подключение…","notice"));
   toast(error.message);
  }
 }
}
function setTab(name){
 for(const tab of ["article","chat","sources","plan","trace"])$(tab+"Tab").hidden=tab!==name;
 for(const b of document.querySelectorAll("[data-tab]"))b.classList.toggle("active",b.dataset.tab===name);
 if(name==="trace")renderTimeline();
 if(name==="chat"){
  closeSource();
  if(state.run)history.replaceState(null,"","#chat="+encodeURIComponent(state.run));
  loadChat();
 }else if(state.run&&location.hash.startsWith("#chat=")){
  history.replaceState(null,"","#run="+encodeURIComponent(state.run));
 }
}
for(const b of document.querySelectorAll("[data-tab]"))b.onclick=()=>setTab(b.dataset.tab);
$("metricsToggle").onclick=()=>$("metricsPanel").hidden=!$("metricsPanel").hidden;

function renderChatComposer(){
 const chat=state.chat, thread=chat?.thread;
 const busy=chat?.sending||chat?.pendingId||thread?.busy;
 $("chatSend").disabled=!thread||!!busy||!$("chatQuestion").value.trim();
 $("chatStatus").textContent=busy?"Ожидаем ответ…":thread?"Уточнение использует API-бюджет.":"Загрузка чата…";
}

function chatAnswer(chat, turn, content){
 const runUrl="/api/runs/"+encodeURIComponent(turn.run_id)+"/article?view=chat";
 if(!chat.articles.has(turn.run_id))chat.articles.set(turn.run_id,api(runUrl));
 chat.articles.get(turn.run_id).then(article=>{
  if(!content.isConnected)return;
  content.innerHTML=article.html;
  for(const heading of content.querySelectorAll("[id]"))heading.id=turn.run_id+"-"+heading.id;
  for(const link of content.querySelectorAll("[data-source]")){
   link.href="/runs/"+encodeURIComponent(turn.run_id)+"/article.html#source-"+encodeURIComponent(link.dataset.source);
   link.target="_blank";
   link.rel="noopener noreferrer";
  }
 }).catch(()=>{
  chat.articles.delete(turn.run_id);
  if(content.isConnected)content.textContent="Ответ доступен по ссылке «Отчёт и журнал».";
 });
}

function renderChat(chat){
 const thread=chat.thread, context=$("chatContext");
 context.replaceChildren();
 if(state.run!==thread.root_run_id){
  const original=node("a","Исходный отчёт","text-button");
  original.href="#run="+encodeURIComponent(thread.root_run_id);
  context.append(original);
 }
 if(thread.as_of)context.append(node("span","Срез знаний · "+dateText(thread.as_of)));
 const signature=JSON.stringify(thread.turns);
 if(chat.signature!==signature){
  chat.signature=signature;
  const list=$("chatTurns");
  list.replaceChildren();
  for(const turn of thread.turns){
   const item=node("li",undefined,"chat-turn");
   const question=node("div",undefined,"chat-user");
   question.append(node("span","Вы","section-label"),node("p",turn.question));
   const answer=node("div",undefined,"chat-assistant");
   const head=node("div",undefined,"chat-answer-head");
   head.append(node("strong","FinMAS"));
   if(turn.state!=="completed")head.append(node("span",labels[turn.state]||turn.state,"tag"));
   if(turn.has_article){
    const details=node("a","Отчёт и журнал","text-button");
    details.href="#run="+encodeURIComponent(turn.run_id);
    head.append(details);
   }
   answer.append(head);
   if(turn.has_article){
    const content=node("div",undefined,"article chat-answer");
    answer.append(content);
    chatAnswer(chat,turn,content);
   }else{
    const message={queued:"Уточнение ожидает запуска.",running:"Сверяю материалы исследования…",
     interrupted:"Уточнение прервано. Его можно отправить снова.",
     cancelled:"Уточнение остановлено."}[turn.state]||turn.error||"Ответ не сохранён.";
    answer.append(node("p",message,"muted small"));
   }
   item.append(question,answer);
   list.append(item);
  }
 }
 renderChatComposer();
}

async function loadChat(){
 const chat=state.chat, id=state.run;
 if(!chat||!id||chat.loading)return;
 chat.loading=true;
 try{
  const thread=await api("/api/runs/"+encodeURIComponent(id)+"/chat");
  if(state.chat!==chat)return;
  chat.thread=thread;
  if(thread.turns.some(turn=>turn.run_id===chat.pendingId))chat.pendingId=null;
  renderChat(chat);
 }catch(error){
  if(state.chat===chat)$("chatStatus").textContent=error.message;
 }finally{
  chat.loading=false;
 }
}

$("chatQuestion").oninput=renderChatComposer;
$("chatForm").onsubmit=async event=>{
 event.preventDefault();
 const chat=state.chat, id=state.run, input=$("chatQuestion");
 const question=input.value.trim();
 if($("chatSend").disabled||!chat?.thread||!id||!question)return;
 const previous=chat.thread.turns.at(-1)?.run_id||chat.thread.root_run_id;
 chat.sending=true;
 $("chatError").textContent="";
 renderChatComposer();
 try{
  const {run_id}=await api("/api/runs/"+encodeURIComponent(id)+"/chat",{question,after_run_id:previous});
  if(state.chat!==chat)return;
  if(input.value.trim()===question)input.value="";
  chat.pendingId=run_id;
  await loadChat();
  $("chatForm").scrollIntoView({block:"end"});
 }catch(error){
  if(state.chat!==chat)return;
  $("chatError").textContent=error.message;
  if(error.status===409)await loadChat();
 }finally{
  chat.sending=false;
  if(state.chat===chat)renderChatComposer();
 }
};
$("repeatRun").onclick=()=>{
 const run=state.currentRun;
 if(run)openNew(run.question,run);
};
function renderRunMeta(run){const status=run.display_state||run.state,m=run.metrics,known=m?.known_token_totals||{};$("runQuestion").textContent=run.question||"";$("runKind").replaceChildren(node("span",modeText([run.mode,run.ablation].filter(Boolean).join("/"))||"Исследование","run-mode"),node("span","/"),node("span",run.retrieval==="frozen"?"Фиксированный корпус":"Живой поиск"));if(run.is_recorded)$("runKind").append(node("span","Записанный пример","tag"));
$("runStatus").replaceChildren();const label=node("span",undefined,"status-label "+status);label.append(node("span",undefined,"status-dot"),node("span",labels[status]||status));$("runStatus").append(label);
const endTime=run.state==="running"?Date.now():Date.parse(run.finished_at||run.created_at);const elapsed=m?.budget?.elapsed_seconds??(endTime-Date.parse(run.created_at))/1000;$("runStatus").append(node("span",fmt(Number.isFinite(elapsed)?Math.max(0,elapsed):null,1)+" с"),node("span",(run.state==="running"?"Известно ":"")+money(m?.cost_usd??m?.known_cost_usd)),node("span","Срез: "+dateText(run.as_of)),node("span",run.quality==="not_evaluated"?"Качество не оценено":(({passed:"Автооценка пройдена",failed:"Автооценка не пройдена",grading_failed:"Ошибка оценщика"}[run.quality]||run.quality||"")+(run.evaluation?(run.evaluation.rubric_version?" · "+run.evaluation.rubric_version:""):""))));
if(run.evaluation){const quality=$("runStatus").lastElementChild;quality.title=run.evaluation.reason||"Автоматическая оценка";const link=node("a",quality.textContent);link.href="/runs/"+state.run+"/grade.json";link.target="_blank";link.title=quality.title;quality.replaceWith(link)}$("runNotices").replaceChildren();if(run.notices?.length){const box=node("div",undefined,"notice"),list=node("ul");list.style.margin="0";list.style.paddingLeft="16px";for(const text of run.notices)list.append(node("li",text));box.append(list);$("runNotices").append(box)}
$("download").href="/runs/"+state.run+"/article.md";$("exportHtml").href="/runs/"+state.run+"/article.html";
$("download").hidden=!run.has_article;$("exportHtml").hidden=!run.has_article;$("repeatRun").disabled=false;
$("metricsPanel").replaceChildren();const metrics=[["Входные токены",fmt(known.prompt_tokens)],["Выходные токены",fmt(known.completion_tokens)],["Вызовы модели",fmt(m?.budget?.model_calls)],["Cache hit / miss",fmt(known.prompt_cache_hit_tokens)+" / "+fmt(known.prompt_cache_miss_tokens)],["Доля cache hit",pct(m?.known_cache_hit_fraction)],["Экономия модельного кеша",money(m?.known_model_cache_savings_usd)]];
for(const [name,value] of metrics){const box=node("div");box.append(node("span",value,"metric-value"),node("span",name,"metric-label"));$("metricsPanel").append(box)}const note=node("div","Фиксированный сравнительный тариф, не счёт провайдера. Покрытие usage: "+pct(m?.usage_coverage),"muted small");note.style.gridColumn="1 / -1";$("metricsPanel").append(note);const actors=Object.entries(m?.by_actor||{});if(actors.length){const wrap=node("div",undefined,"table-scroll");wrap.style.gridColumn="1 / -1";const table=node("table",undefined,"comparison-table"),head=node("tr");for(const title of ["Роль","HTTP","Вход","Выход","Hit / miss","Модель, $"])head.append(node("th",title));const thead=node("thead");thead.append(head);table.append(thead);const tbody=node("tbody");for(const [name,a] of actors){const row=node("tr");for(const value of [name,fmt(a.http_attempts),fmt(a.known_prompt_tokens),fmt(a.known_completion_tokens),fmt(a.known_cache_hit_tokens)+" / "+fmt(a.known_cache_miss_tokens),money(a.known_model_cost_usd)])row.append(node("td",value));tbody.append(row)}table.append(tbody);wrap.append(node("div","Известные токены и стоимость модели по ролям","muted small"),table);$("metricsPanel").append(wrap)}}
async function updateRun(){
 if(!state.run||state.runDone)return;
 const id=state.run, selection=state.runSelection;
 if(state.requestSelection===selection)return;
 state.requestSelection=selection;
 try{
  let data;
  for(let page=0;page<8;page++){
   data=await api("/api/runs/"+encodeURIComponent(id)+"?after="+state.after);
   if(state.runSelection!==selection)return;
   state.after=data.next_after;
   for(const event of data.events){state.events.push(event);appendEvent(event)}
   if(data.events.length<40)break;
  }
  const run=data.run;
  state.currentRun=run;
  renderRunMeta(run);
  renderCoordination(data.coordination,id);
  $("eventCount").textContent=state.events.length;
  const key=id+":"+run.finished_at;
  if(run.has_article&&state.articleKey!==key){
   const article=await api("/api/runs/"+encodeURIComponent(id)+"/article");
   if(state.runSelection!==selection)return;
   $("article").innerHTML=article.html;
   state.sources=article.sources;
   state.cited=new Set([...(article.run.validation?.cited_source_ids||[]),...(article.linked_source_ids||[])]);
   state.articleKey=key;
   renderSources(article);
   for(const a of $("article").querySelectorAll("[data-source]"))a.onclick=e=>{e.preventDefault();openSource(a.dataset.source)};
  }else if(!run.has_article){
   const phase=[...state.events].reverse().find(e=>e.kind==="phase")?.phase;
   const messages={queued:"Исследование ожидает запуска.",failed:"Исследование завершилось с ошибкой. Подробности — во вкладке «Ход работы».",partial:"Недостаточно данных для завершённого отчёта.",interrupted:"Исследование прервано.",cancelled:"Исследование остановлено.",completed:"В этом исследовании отчёт отсутствует."};
   const message=messages[run.state]||(phase==="writing"?"Факты собраны. Готовится полный отчёт…":"Агенты собирают и проверяют факты…");
   $("article").replaceChildren(node("div",message,"article-loading"));
   if(run.state==="running")for(let i=0;i<3;i++)$("article").append(node("span",undefined,"loading-line"));
  }
  if(!$("traceTab").hidden)renderTimeline();
  state.runDone=["completed","partial","failed","interrupted","cancelled"].includes(run.state)&&data.events.length<40;
 }finally{
  if(state.requestSelection===selection)state.requestSelection=null;
 }
}
function sourceTags(source,cited){const wrap=node("div",undefined,"source-tags");wrap.append(node("span",levels[source.retrieval_level]||source.retrieval_level||"Источник","tag"));if(cited)wrap.append(node("span","Цитируется","tag good"));if(source.temporal_status==="unknown")wrap.append(node("span","Дата не подтверждена","tag warn"));if(source.temporal_status==="after_cutoff")wrap.append(node("span","Позже среза","tag warn"));return wrap}
function renderSources(article){$("sourceCount").textContent=state.sources.length;const cited=state.cited;$("sourcesHint").textContent=cited.size+" цитируются · "+state.sources.length+" найдено";$("sourcesList").replaceChildren();const sources=[...state.sources].sort((a,b)=>Number(cited.has(b.id))-Number(cited.has(a.id))||parseInt(a.id.slice(1))-parseInt(b.id.slice(1)));for(const source of sources){const row=node("button",undefined,"source-row"),body=node("div");row.append(node("span",source.id,"source-number"));body.append(node("div",domain(source.url),"domain"),node("div",source.title,"source-title"),sourceTags(source,cited.has(source.id)),node("div",source.text.slice(0,240),"source-preview"));row.append(body);row.onclick=()=>openSource(source.id);$("sourcesList").append(row)}
if(!sources.length)$("sourcesList").append(empty("Источники не получены"));$("toc").replaceChildren();if(article.toc.length){$("toc").hidden=false;for(const item of article.toc){const a=node("a",item.text);a.href="#"+item.id;a.onclick=e=>{e.preventDefault();$(item.id)?.scrollIntoView({behavior:"smooth",block:"start"})};$("toc").append(a)}$("article").before($("toc"))}}
function openSource(id){const source=state.sources.find(s=>s.id===id);if(!source)return;$("sourcePanel").hidden=false;$("runWorkspace").classList.add("with-source");const detail=$("sourceDetail");detail.replaceChildren(node("div",domain(source.url),"domain"),node("h2",source.title),sourceTags(source,state.cited?.has(source.id)));detail.append(node("div",source.source_date?(source.date_basis==="historical_observation_not_publication_archive"?"Период данных: ":"Дата источника: ")+dateText(source.source_date):"Дата публикации не установлена","muted small"));const original=httpLink(source.discovered_url)||httpLink(source.url);if(original){const a=node("a","Открыть оригинал","source-open");a.href=original;a.target="_blank";a.rel="noopener noreferrer";a.append(icon("link"));detail.append(a)}if(["search_summary","official_search_excerpt"].includes(source.retrieval_level))detail.append(node("div","Получена поисковая выдержка. Полный документ в этом запуске не прочитан.","notice"));if(source.retrieval_level==="curated_primary_facts")detail.append(node("div","Сохранена сводка фактов, проверенных по первичному документу. Это не полный текст страницы.","form-hint"));const displayText=["full_page","search_summary","official_search_excerpt"].includes(source.retrieval_level)?source.text.replace(/\\([^\p{L}\p{N}\s])/gu,"$1"):source.text;const input=node("input");input.placeholder="Найти в источнике…";input.setAttribute("aria-label","Поиск в источнике");input.style.width="100%";input.style.marginTop="18px";const text=node("div",displayText,"source-text");input.oninput=()=>{text.replaceChildren();const query=input.value.trim(),position=displayText.toLowerCase().indexOf(query.toLowerCase());if(query&&position>=0){text.append(document.createTextNode(displayText.slice(0,position)),node("mark",displayText.slice(position,position+query.length)),document.createTextNode(displayText.slice(position+query.length)));text.querySelector("mark").scrollIntoView({block:"center"})}else text.textContent=displayText};detail.append(input,text);if(source.observed_excerpts?.length){const observed=node("details");observed.append(node("summary","Фрагменты, переданные модели · "+source.observed_excerpts.length),node("div",source.observed_excerpts.join("\n\n────────\n\n"),"source-text"));detail.append(observed)}const debug=node("details");debug.append(node("summary","Метаданные источника"),node("pre",JSON.stringify(Object.fromEntries(Object.entries(source).filter(([k])=>!["text","model_text","observed_excerpts","search_summary"].includes(k))),null,2)));detail.append(debug)}
function closeSource(){$("sourcePanel").hidden=true;$("runWorkspace").classList.remove("with-source")}
$("closeSource").onclick=closeSource;
const eventNames={http_started:"Запрос отправлен",http_finished:"Ответ получен",tool_started:"Инструмент запущен",tool_finished:"Результат инструмента",model_message:"Ответ модели",phase:"Этап",run_started:"Начало исследования",agent_finished:"Агент завершил работу",warning:"Предупреждение",run_error:"Ошибка запуска",agent_error:"Ошибка агента",workflow_stage:"Этап Workflow",source_excluded:"Источник исключён",budget_reached:"Достигнут лимит",retry:"Повтор запроса",task_assigned:"Выдано задание",task_started:"Задание начато",task_finished:"Задание завершено",assignment_rejected:"Задание отклонено",role_tool_denied:"Инструмент запрещён роли",http_reused:"Повторное использование ответа",agent_handoff:"Переданы факты и источники"};
function appendEvent(event){const error=event.error||event.state&&event.state!=="ok";const item=node("details",undefined,"event"+(error?" error":"")),summary=node("summary");const actor={coordinator:"Координатор",documents:"Отчётность",verification:"Проверка",numbers:"Числа",events:"События",analyst:"Аналитик",single:"Single",workflow:"Workflow"}[event.actor]||event.actor||"Система";summary.append(node("span",timeText(event.at),"event-time"),node("span",actor+" · "+(eventNames[event.kind]||event.kind)+(event.tool?" · "+event.tool:""),"event-title"));if(event.total_seconds!=null)summary.append(node("span",fmt(event.total_seconds,2)+" с","event-time"));item.append(summary,node("pre",JSON.stringify(event,null,2)));$("events").append(item)}
function renderTimeline(){const requests=new Map();for(const e of state.events){if(e.kind==="http_started")requests.set(e.request_id,{...e,start:Date.parse(e.at)});if(e.kind==="http_finished"&&requests.has(e.request_id))requests.get(e.request_id).end=Date.parse(e.at)}const values=[...requests.values()];$("traceOverview").replaceChildren();if(!values.length){$("traceOverview").append(node("div","Таймлайн появится после первого запроса.","muted small"));return}const first=Math.min(...values.map(r=>r.start)),end=Math.max(...values.map(r=>r.end||Date.now())),span=Math.max(end-first,1);for(const actor of [...new Set(values.map(r=>r.actor))]){const row=node("div",undefined,"timeline-row"),track=node("div",undefined,"timeline-track");row.append(node("span",actor,"timeline-label"));for(const r of values.filter(r=>r.actor===actor)){const bar=node("span",undefined,"timeline-bar"+(r.api_kind==="model"?" model":""));bar.style.left=100*(r.start-first)/span+"%";bar.style.width=Math.max(.5,100*((r.end||end)-r.start)/span)+"%";bar.title=r.api_kind+" · "+fmt(((r.end||end)-r.start)/1000,2)+" с";track.append(bar)}row.append(track);$("traceOverview").append(row)}$("traceOverview").append(node("div","Тёмные отрезки — модель; светлые — инструменты. Шкала "+fmt(span/1000,1)+" с. HTTP-заголовки не являются TTFT.","timeline-legend"))}
function renderBenchTasks(){const dataset=$("benchDataset").value,previous=state.taskDataset===dataset?new Set([...$("benchTasks").querySelectorAll("input:checked")].map(i=>i.value)):null;state.taskDataset=dataset;const tasks=state.catalog.tasks[dataset]||[];$("benchTasks").replaceChildren();const defaults=new Set(["RF02","RF06","RF11","RF12"]);for(const task of tasks){const label=node("label",undefined,"task-choice"),input=node("input");input.type="checkbox";input.value=task.id;input.checked=previous?previous.has(task.id):task.id.startsWith("RF")?defaults.has(task.id):tasks.indexOf(task)<3;input.onchange=()=>{renderPlan();renderCorpora()};label.title=task.question;label.append(input,node("span",task.id+" · "+(families[task.id]||task.family)));$("benchTasks").append(label)}renderPlan()}
function renderCorpora(){
 const dataset=$("benchDataset").value,current=$("benchCorpus").value;
 const selected=[...$("benchTasks").querySelectorAll("input:checked")].map(i=>i.value);
 const ids=selected.length?selected:(state.catalog.tasks[dataset]||[]).map(t=>t.id);
 const available=state.catalog.corpora.filter(c=>ids.length&&ids.every(id=>c.task_ids.includes(id)));
 $("benchCorpus").replaceChildren();
 for(const corpus of available){const o=node("option",corpus.name+" · "+corpus.documents+" источников");o.value=corpus.id;$("benchCorpus").append(o)}
 const fixed=["holdout","review","dependency"].includes(dataset);
 const live=node("option","Живой поиск · исследовательское сравнение");live.value="live";$("benchCorpus").append(live);
 if(available.some(c=>c.id===current)||!fixed&&current==="live")$("benchCorpus").value=current;
 $("prepareCorpus").hidden=fixed;
 const corpus=state.catalog.corpora.find(c=>c.id===$("benchCorpus").value);
 $("corpusNotice").textContent=corpus?"Фиксированный корпус: "+corpus.documents+" источников, "+corpus.evidence_gaps+" отмеченных ограничений.":"Живой поиск может вернуть разные страницы при повторных запусках.";
}
function renderPlan(){const tasks=[...$("benchTasks").querySelectorAll("input:checked")].length,modes=[...document.querySelectorAll('[name="benchMode"]:checked')].length,repeats=Number($("benchRepeats").value)||0;$("benchPlan").textContent=tasks*modes*repeats+" эпизодов · "+tasks+" задачи × "+modes+" режима × "+repeats+" повтора"}
$("benchDataset").onchange=()=>{renderBenchTasks();renderCorpora()};$("benchCorpus").onchange=renderCorpora;$("benchRepeats").oninput=renderPlan;for(const e of document.querySelectorAll('[name="benchMode"]'))e.onchange=renderPlan;
$("benchAblation").onchange=()=>{if($("benchAblation").value)for(const e of document.querySelectorAll('[name="benchMode"]'))e.checked=e.value==="coordinated";renderPlan()};
$("selectAllTasks").onclick=()=>{const inputs=[...$("benchTasks").querySelectorAll("input")],all=inputs.every(i=>i.checked);for(const input of inputs)input.checked=!all;renderPlan();renderCorpora()};
function benchPayload(){
 return {
  dataset:$("benchDataset").value,
  ids:[...$("benchTasks").querySelectorAll("input:checked")].map(i=>i.value),
  modes:[...document.querySelectorAll('[name="benchMode"]:checked')].map(i=>i.value),
  repeats:Number($("benchRepeats").value),
  workers:Number($("benchWorkers").value),
  extended_budget:$("extendedBudget").checked,
  corpus:$("benchCorpus").value,
  ablation:$("benchAblation").value||undefined,
  evaluate:$("benchEvaluate").checked
 };
}
$("startBench").onclick=async()=>{$("benchError").textContent="";const body=benchPayload();if(!body.ids.length){$("benchError").textContent="Выберите хотя бы одну задачу";return}$("startBench").disabled=true;try{await api("/api/bench",body);toast("Сравнение добавлено в очередь");await refresh()}catch(e){$("benchError").textContent=e.message}finally{$("startBench").disabled=false}};
$("prepareCorpus").onclick=async()=>{const body=benchPayload();$("prepareCorpus").disabled=true;try{await api("/api/prepare",{dataset:body.dataset,ids:body.ids.length?body.ids:undefined});toast("Сбор общего корпуса добавлен в очередь");await refresh()}catch(e){toast(e.message)}finally{$("prepareCorpus").disabled=false}};
function comparisonTable(rows){const wrap=node("div",undefined,"table-scroll"),table=node("table",undefined,"comparison-table"),head=node("tr");for(const label of ["Архитектура","Запусков","Завершены","Автооценка","avg@3","p95, с","Цена успеха","Среднее время, с","Средняя стоимость","Cache hit"])head.append(node("th",label));const thead=node("thead");thead.append(head);table.append(thead);const tbody=node("tbody");for(const r of rows){const tr=node("tr");for(const value of [modeText(r.mode),r.runs,r.execution_completed,r.quality_pass_rate==null?"Не оценено":pct(r.quality_pass_rate),r.avg_at_3==null?"—":pct(r.avg_at_3),fmt(r.p95_seconds,1),money(r.solver_cost_per_success_usd),fmt(r.mean_seconds,1),money(r.mean_cost_usd),pct(r.known_weighted_cache_hit_fraction)])tr.append(node("td",String(value)));tbody.append(tr)}table.append(tbody);wrap.append(table);return wrap}
function renderBatches(){const signature=JSON.stringify(state.batches);if(state.batchSignature===signature)return;state.batchSignature=signature;const list=$("batchList");list.replaceChildren();if(!state.batches.length)list.append(empty("Здесь появятся результаты сравнения. Начните с трёх задач и двух повторов."));for(const batch of state.batches){const card=node("div",undefined,"batch-card"),head=node("div",undefined,"batch-card-head");head.append(node("button",(batch.dataset||"Набор")+" · "+batch.finished_runs+" / "+batch.planned_runs+" эпизодов","batch-card-title text-button"),node("span",labels[batch.state]||batch.state,"tag"));card.append(head,node("div",batch.id+" · "+(batch.retrieval==="frozen"?"Фиксированный корпус":"Живые источники"),"batch-card-meta"),comparisonTable(batch.rows));card.onclick=()=>loadBatch(batch.id).catch(e=>toast(e.message));list.append(card)}}
async function loadBatch(id,scroll=true){state.batch=id;const {batch,summary}=await api("/api/batches/"+id),view=$("batchDetail");view.replaceChildren();view.className="surface batch-detail";view.append(node("h2","Результаты по задачам"),node("p",batch.limits||"","muted small"));if(batch.workers)view.append(node("p","До "+batch.workers+" одновременных запусков в серии","muted small"));if(summary.rows)view.append(comparisonTable(summary.rows));view.append(node("p","Автооценка модели требует ручной проверки. Статус «готово» означает завершение выполнения.","muted small"));for(const result of batch.results){const row=node("div",undefined,"batch-result"),button=node("button",result.task_id+" · "+result.mode+" · повтор "+result.repeat);button.onclick=()=>location.hash="run="+result.run_id;row.append(button,node("span",labels[result.state]||result.state,"tag"));if(result.quality)row.append(node("span",{passed:"Автооценка: пройдена",failed:"Автооценка: не пройдена",grading_failed:"Ошибка оценщика",not_evaluated:"Не оценено"}[result.quality]||result.quality,"tag"));view.append(row)}const regrade=node("button","Переоценить по новым критериям · API","primary-button");regrade.style.marginTop="18px";regrade.onclick=async()=>{regrade.disabled=true;try{await api("/api/eval",{batch:id,force:true});toast("Платная переоценка добавлена в очередь. Предыдущие оценки сохранены.");await refresh()}catch(e){toast(e.message)}finally{regrade.disabled=false}};view.append(regrade);if(scroll)view.scrollIntoView({behavior:"smooth",block:"start"})}
$("refreshBatches").onclick=()=>refresh().catch(e=>toast(e.message));
function renderJobs(){const jobs=state.jobs.filter(j=>j&&(["queued","running"].includes(j.state)||j.state==="failed"&&!state.dismissedJobs?.has(j.run_id)));$("jobs").replaceChildren();for(const job of jobs){const row=node("div",undefined,"job"),info=node("div",undefined,"job-info");const names={benchmark:"Сравнение архитектур",preparation:"Сбор общего корпуса",diagnostics:"Проверка подключений",evaluation:"Переоценка ответов"};info.append(node("strong",(names[job.kind]||job.kind)+" · "+(labels[job.state]||job.state)));const evaluating=job.phase==="evaluation";
 let text=evaluating?"Слепая оценка ответов":job.current?"Завершён "+job.current.task_id+" · "+modeText(job.current.mode)+" · повтор "+job.current.repeat:job.state==="queued"?"Ожидает запуска":"Выполняется";
 if(job.total!=null&&!evaluating)text+=" · "+job.completed+" / "+job.total;
 if(job.state==="running"&&job.parameters?.workers>1)text+=" · до "+job.parameters.workers+" одновременно";
 info.append(node("small",text));if(job.total&&!evaluating){const progress=node("div",undefined,"job-progress"),bar=node("i");bar.style.width=(100*job.completed/job.total)+"%";progress.append(bar);info.append(progress)}if(job.state==="failed"){info.append(node("small",job.error||"Подробности в журнале задания","diagnostic-error"));const dismiss=node("button","Скрыть","quiet-button");dismiss.onclick=()=>{state.dismissedJobs??=new Set();state.dismissedJobs.add(job.run_id);renderJobs()};row.append(info,dismiss);$("jobs").append(row);continue}row.append(info);if(job.kind==="benchmark"){const stop=node("button","Остановить после текущих","quiet-button");stop.onclick=async()=>{await api("/api/jobs/"+job.run_id+"/cancel",{});stop.disabled=true;stop.textContent="Остановка запрошена"};row.append(stop)}$("jobs").append(row)}}
async function loadDiagnostics(){state.diagnostics=await api("/api/diagnostics");const previous=$("doctorReports").value;$("doctorReports").replaceChildren();for(const item of state.diagnostics){const option=node("option",item.name);option.value=item.name;$("doctorReports").append(option)}if(state.diagnostics.some(d=>d.name===previous))$("doctorReports").value=previous;renderDiagnostics();renderSystem()}
function renderSystem(){const h=state.health||{};$("systemInfo").replaceChildren();for(const [label,value] of [["Модель",h.model||"—"],["Общий бюджет",h.limits?String(h.limits.model_calls)+" вызовов · "+String(h.limits.episode_seconds)+" с":"Не указан"],["Ключ модели",h.model_key_configured?"Задан":"Не задан"],["Ключ поиска и чтения",h.web_key_configured?"Задан":"Не задан"]]){const n=node("div",undefined,"system-item");n.append(node("small",label),node("strong",value));$("systemInfo").append(n)}}
function renderDiagnostics(){const selected=state.diagnostics.find(d=>d.name===$("doctorReports").value);$("doctorResults").replaceChildren();if(!selected){$("doctorResults").append(empty("Проверок пока нет. Запустите диагностику подключений."));return}const report=selected.report;if(report.recorded)$("doctorResults").append(node("div","Записанные наблюдения пользователя. Для текущего состояния выполните новую проверку.","notice"));for(const probe of report.probes){const row=node("div",undefined,"diagnostic-row"),head=node("div",undefined,"diagnostic-row-head"),good=probe.state==="ok";head.append(node("span",undefined,"status-dot"+(good?"":" bad")),node("strong",probe.name),node("span",probe.state,"tag"+(good?" good":" warn")),node("span",probe.total_seconds!=null?fmt(probe.total_seconds,2)+" с":"—","muted small"));row.append(head);if(probe.url)row.append(node("div",probe.url,"domain"));if(probe.error)row.append(node("div",probe.error,"diagnostic-error"));$("doctorResults").append(row)}}
$("doctorReports").onchange=renderDiagnostics;
$("startDoctor").onclick=async()=>{$("startDoctor").disabled=true;try{await api("/api/diagnostics",{paid:$("doctorPaid").checked});toast("Проверка подключений добавлена в очередь");await refresh()}catch(e){toast(e.message)}finally{$("startDoctor").disabled=false}};
async function refresh(){
 if(state.polling)return;
 state.polling=true;
 try{
  const oldJobs=state.jobs;
  [state.runs,state.batches,state.jobs]=await Promise.all([api("/api/runs"),api("/api/batches"),api("/api/jobs")]);
  renderHistory();renderBatches();renderJobs();renderConnection(true);
  const completed=state.jobs.some(j=>j&&j.state==="completed"&&!oldJobs.some(old=>old?.run_id===j.run_id&&old.state==="completed"));
  if(completed){
   await loadCatalog();
   if(state.view==="diagnostics")await loadDiagnostics();
   if(state.batch)await loadBatch(state.batch,false);
   state.runDone=false;
  }
  if(state.run&&state.view==="research"){
   await pollSelectedRun();
   if(!$("chatTab").hidden&&(!state.chat?.thread||state.chat.thread.busy||state.chat.pendingId))await loadChat();
  }
 }catch(error){renderConnection(false);throw error}
 finally{state.polling=false}
}
(async()=>{try{state.health=await api("/api/health");document.querySelector('[data-tab="chat"]').hidden=!state.health.research_chat;$("profileText").textContent=state.health.model;document.querySelector(".version-link").textContent="v"+state.health.version;renderConnection(true);if(!state.health.model_key_configured){$("globalNotice").hidden=false;$("globalNotice").textContent="Для новых исследований задайте ключ в .env. Просмотр сохранённых исследований, источников и интерфейса доступен без API-вызовов."}await loadCatalog();await refresh();await route();renderSystem()}catch(e){renderConnection(false);toast(e.message)}})();
setInterval(()=>refresh().catch(()=>{}),2000);

function renderCoordination(board,id){
 const signature=JSON.stringify([id,board]);if(state.coordinationSignature===signature)return;state.coordinationSignature=signature;
 const container=$("coordinationPlan");container.replaceChildren();$("planDownload").hidden=!board;
 if(!board){container.append(empty("У этой архитектуры нет выбирающего команду координатора. В исходной MAS fixed роли назначены программой заранее."));return}
 $("planDownload").href="/runs/"+id+"/coordination.json";
 container.append(node("p",board.route==="direct"?"Прямой маршрут: координатор собирает данные сам, исследователи не назначены.":"Командный маршрут: координатор создаёт экземпляры шаблонов под отдельные задачи. Независимые ветки работают параллельно, зависимые получают их результаты.","muted"));
 const templates=state.catalog.agents||[];
 if(templates.length){const pool=node("details",undefined,"agent-pool");pool.append(node("summary","Доступные шаблоны · "+templates.length+" · запускаются по необходимости"));const grid=node("div",undefined,"agent-pool-grid");for(const role of templates){const card=node("div",undefined,"agent-template");card.append(node("strong",role.title),node("small",role.role+" · "+role.tools.join(", ")));grid.append(card)}pool.append(grid);container.append(pool)}
 for(const task of board.tasks||[]){
  const row=node("section",undefined,"coordination-task"),head=node("div",undefined,"agent-task-head");
  head.append(node("h3",task.role_title||task.role),node("span",labels[task.status]||task.status,"tag"));row.append(head,node("p",task.task_id+" · "+(task.template||task.role),"muted small"),node("p",task.goal));
  const details=node("details");details.append(node("summary","Назначение, зависимости и лимиты"));
  for(const [label,value] of [["Факты",(task.owns||[]).join(", ")],["Причина",task.reason],["Зависимости",(task.depends_on||[]).join(", ")||"Независимое задание"],["Инструменты",(task.allowed_tools||[]).join(", ")],["Бюджет",String(task.max_calls)+" вызова модели максимум"]])details.append(node("p",label+": "+value,"muted small"));
  row.append(details);
  const h=task.handoff;
  if(h){const result=node("div",undefined,"agent-handoff");result.append(node("div","Результат агента","section-label"),node("p",h.summary));
   if(h.findings?.length){const wrap=node("div",undefined,"report-table"),table=node("table"),thead=node("thead"),tr=node("tr"),tbody=node("tbody");for(const text of ["Факт / вывод","Значение","Период","Источники"])tr.append(node("th",text));thead.append(tr);table.append(thead);
    for(const fact of h.findings){const r=node("tr");r.append(node("td",fact.claim),node("td",[fact.value,fact.unit].filter(Boolean).join(" ")||"—"),node("td",fact.period||"—"));const cites=node("td");for(const ref of fact.citations||[]){const url=httpLink(ref.url);if(!url)continue;const a=node("a","["+ref.id+"] ");a.href=url;a.target="_blank";a.rel="noopener noreferrer";cites.append(a)}r.append(cites);tbody.append(r)}table.append(tbody);wrap.append(table);result.append(wrap)}
   if(h.sources?.length){const links=node("div",undefined,"handoff-sources");for(const source of h.sources){const url=httpLink(source.url);if(!url)continue;const a=node("a","["+source.id+"] "+(source.title||domain(source.url)));a.href=url;a.target="_blank";a.rel="noopener noreferrer";links.append(a)}result.append(links)}
   if(h.missing_evidence?.length)result.append(node("p","Не хватает: "+h.missing_evidence.join("; "),"diagnostic-error"));
   if(h.warnings?.length)result.append(node("p",h.warnings.join("; "),"muted small"));
   if(h.issues?.length)result.append(node("p","Проблемы ссылок/формата: "+h.issues.join("; "),"diagnostic-error"));
   row.append(result);
  }
  if(task.error)row.append(node("p",task.error,"diagnostic-error"));container.append(row);
 }
 if(board.tasks?.some(t=>t.handoff)){const links=node("div",undefined,"handoff-downloads");for(const [file,label] of [["handoffs.json","Все результаты JSON"],["prompts.json","Промпты этого запуска"],["agent_manifest.json","Шаблоны и версии"]]){const a=node("a",label);a.href="/runs/"+id+"/"+file;a.target="_blank";a.rel="noopener";links.append(a)}container.append(links)}
 if(board.rejections?.length)container.append(node("p","Отклонённых назначений: "+board.rejections.length+". Причины доступны в ходе работы и JSON.","notice"));
}
