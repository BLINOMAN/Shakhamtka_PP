'use strict';
const $ = id => document.getElementById(id);
const base = '/v1/checklist-agent';
const state = {pid:null, checklist:null, cell:null, run:null, generation:0, offset:null, pdf:null};
const columnNames = {normative_parameters:'Нормативные параметры', tolerance:'Погрешность'};
const statuses = {pending:'Не подтверждено',in_progress:'В работе',skipped:'Пропущено',confirmed:'Подтверждено'};
const progressNames = {pending:'Ожидает обработки',processing:'Обрабатывается',completed:'Обработан',partial:'Частично обработан',failed:'Ошибка',queued:'В очереди',running:'Выполняется',interrupted:'Прервано',completed_with_errors:'Завершено с замечаниями',cancelling:'Отмена запрошена…',cancelled:'Обработка отменена'};
function element(tag, text, className){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(className)e.className=className;return e;}
function error(e){$('error').textContent=e.message||String(e);$('error').hidden=false;setTimeout(()=>$('error').hidden=true,12000);}
async function api(path, options={}){
  const headers = {'X-API-Key':sessionStorage.getItem('agentApiKey')||'', ...(options.headers||{})};
  if(options.body && typeof options.body==='string')headers['Content-Type']='application/json';
  const r=await fetch(base+path,{...options,headers});
  if(!r.ok){let data;try{data=await r.json();}catch{data={detail:r.statusText};}throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail));}
  return options.blob ? r.blob() : r.json();
}
const projectPath = () => `/projects/${state.pid}`;
function ensureProject(){if(!state.pid)throw Error('Сначала создайте или выберите проект.');}
function wire(id, callback, event='click'){$(id).addEventListener(event,async e=>{try{await callback(e);}catch(err){error(err);}});}
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function loadProjects(preferred){
  const projects=await api('/projects');$('projects').replaceChildren();
  if(!projects.length){$('projects').append(element('option','Нет проектов'));$('projectForm').hidden=false;return;}
  for(const p of projects){const o=element('option',p.name);o.value=p.id;$('projects').append(o);}
  $('projects').value=preferred||localStorage.getItem('agentProject')||projects[0].id;
  if(!$('projects').value)$('projects').value=projects[0].id;
  await openProject($('projects').value);
}
function resetCell(){
  state.cell=null;state.run=null;state.generation++;$('current').textContent='Выберите ячейку';$('cellContext').textContent='';
  $('value').value='';$('sources').replaceChildren();$('history').replaceChildren();$('searchStatus').textContent='';$('sourceCount').textContent='0';$('more').hidden=true;
  for(const id of ['value','saveValue','confirm','skip','message','send','notUseful','refreshSearch'])$(id).disabled=true;
}
async function openProject(pid){
  state.pid=pid;localStorage.setItem('agentProject',pid);state.checklist=null;resetCell();
  const p=await api(projectPath());if(pid!==state.pid)return;$('projectInfo').textContent=[p.building_label,p.engineering_system].filter(Boolean).join(' · ');
  $('checklists').replaceChildren();$('rows').replaceChildren();$('title').textContent=p.name;$('counts').textContent='';
  for(const c of p.checklists){const o=element('option',c.title);o.value=c.id;$('checklists').append(o);}
  await loadDocuments();
  if(p.checklists.length)await loadChecklist(p.checklists[0].id,true);
  const running=p.jobs.find(j=>['running','queued'].includes(j.status));
  if(running)pollJob(running.id,pid).catch(error);
}
async function loadDocuments(){
  if(!state.pid)return;
  const pid=state.pid, docs=await api(`/projects/${pid}/documents`);if(pid!==state.pid)return;
  $('docList').replaceChildren();
  for(const d of docs){
    if(d.hidden&&!$('showHidden').checked)continue;
    const box=element('div',undefined,'doc');box.append(element('strong',d.original_name));
    if(d.hidden)box.append(element('div','Скрыт · исключён из новых поисков','muted'));
    const visibility=element('button',d.hidden?'Вернуть документ':'Скрыть документ','secondary');
    visibility.onclick=async()=>{visibility.disabled=true;try{await api(`/projects/${pid}/document-versions/${d.id}/visibility`,{method:'PATCH',body:JSON.stringify({hidden:!d.hidden})});resetCell();await loadDocuments();}catch(e){error(e);visibility.disabled=false;}};
    box.append(visibility);
    box.append(element('div',`${d.is_active?'':'Архив · '}${progressNames[d.processing_status]||d.processing_status} · ${d.completed_page}/${d.page_count||'?'} стр.`));
    if(!d.revision_date)box.append(element('div','Дата редакции не установлена','muted'));
    if(d.processing_error)box.append(element('div',d.processing_error,'problem'));
    if(['pending','queued','processing','interrupted','cancelling','cancelled'].includes(d.processing_status)){
      const resume=d.processing_status==='cancelled';
      const button=element('button',resume?'Вернуть в очередь':d.processing_status==='cancelling'?'Ожидание остановки…':'Отменить обработку','secondary');
      button.disabled=d.processing_status==='cancelling';
      button.onclick=async()=>{button.disabled=true;try{await api(`/projects/${pid}/document-versions/${d.id}/${resume?'resume':'cancel'}`,{method:'POST'});await loadDocuments();}catch(e){error(e);button.disabled=false;}};
      box.append(button);
      if(d.processing_status==='cancelling')box.append(element('p','Текущая операция завершается. Новые запросы отправляться не будут.','muted'));
    }
    if(d.warnings.length){const warning=element('details');warning.append(element('summary',`Замечания: ${d.warnings.length}`));for(const w of d.warnings)warning.append(element('p',`Стр. ${w.page}: ${w.message}`,'problem'));box.append(warning);}
    const overview=element('button','Обзор листов','secondary');
    overview.onclick=()=>showOverview(pid,d).catch(error);box.append(overview);
    const retry=element('button','Повторить ошибочные страницы','secondary');
    retry.onclick=async()=>{try{const job=await api(`/projects/${pid}/document-versions/${d.id}/retry-pages`,{method:'POST'});await pollJob(job.id,pid);}catch(e){error(e);}};
    if(d.processing_status==='partial'||d.processing_status==='failed')box.append(retry);
    const edit=element('details');edit.append(element('summary','Редакция документа'));
    const date=element('input');date.type='date';date.value=d.revision_date||'';
    const family=element('input');family.value=d.document_family_id;family.title='Одинаковый ID для редакций одного документа';
    const dateLabel=element('label','Дата изменения');dateLabel.append(date);const familyLabel=element('label','ID семейства редакций');familyLabel.append(family);
    const save=element('button','Сохранить редакцию','secondary');save.onclick=async()=>{try{await api(`/projects/${pid}/documents/${d.document_id}/versions/${d.id}`,{method:'PATCH',body:JSON.stringify({document_family_id:family.value,revision_date:date.value||null,revision_label:d.revision_label})});await loadDocuments();}catch(e){error(e);}};
    edit.append(dateLabel,familyLabel,save);box.append(edit);$('docList').append(box);
  }
}
async function loadChecklist(id,auto=false){
  const pid=state.pid, c=await api(`/projects/${pid}/checklists/${id}`);if(pid!==state.pid)return;
  state.checklist=c;$('title').textContent=c.title;$('counts').textContent=`Пустых: ${c.summary.empty} · Не подтверждено: ${c.summary.unconfirmed}`;
  $('rows').replaceChildren();
  for(const w of c.works){
    const tr=element('tr'),label=element('td');label.append(element('div',w.original_work_name),element('small',[w.engineering_system,w.equipment,w.zone,w.parameter_label].filter(Boolean).join(' · '),'muted'));tr.append(label);
    for(const cell of w.cells){const td=element('td'),button=element('button',cell.value===null||cell.value===''?'Не заполнено':String(cell.value),'cell'+(state.cell?.id===cell.id?' active':''));button.append(element('small',statuses[cell.status]));button.onclick=()=>selectCell(cell.id).catch(error);td.append(button);tr.append(td);}
    $('rows').append(tr);
  }
  if(auto){
    const next=await api(`/projects/${pid}/checklists/${id}/next`);
    if(next.cell_id)await selectCell(next.cell_id);
  }
}
async function selectCell(id){
  const work=state.checklist.works.find(w=>w.cells.some(c=>c.id===id));if(!work)return;
  state.cell=work.cells.find(c=>c.id===id);state.run=null;const generation=++state.generation;
  $('current').textContent=columnNames[state.cell.column_key];$('cellContext').textContent=work.original_work_name;
  $('value').value=state.cell.value??'';$('message').value='';$('sources').replaceChildren();$('more').hidden=true;
  for(const control of ['value','saveValue','confirm','skip','message','send','notUseful','refreshSearch'])$(control).disabled=false;
  await loadChecklist(state.checklist.id);await loadHistory(id);
  const candidates=await api(`${projectPath()}/cells/${id}/page-candidates`);
  const nav=$('pageCandidates');nav.replaceChildren();
  for(const p of candidates.items){const b=element('button',`${p.sheet_title||p.document_code} · стр. ${p.pdf_page}`,'secondary');b.title=p.explanation;b.onclick=()=>openSource({...p,filename:p.sheet_title||p.document_code,page:p.pdf_page}).catch(error);nav.append(b);}
  nav.append(element('p',candidates.warning,'muted'));
  $('searchStatus').textContent='Запуск поиска…';
  try{const run=await api(`${projectPath()}/cells/${id}/select`,{method:'POST'});if(generation!==state.generation)return;await watchRun(run,generation);}catch(e){if(generation===state.generation)$('searchStatus').textContent=e.message;}
}
async function loadHistory(cid){
  const history=await api(`${projectPath()}/history?cell_id=${cid}`);if(state.cell?.id!==cid)return;
  $('history').replaceChildren();for(const m of history){$('history').append(element('div',(m.role==='user'?'Инженер: ':'Помощник: ')+m.content,'turn '+m.role));}
  $('history').scrollTop=$('history').scrollHeight;
}
async function watchRun(run,generation){
  const pid=state.pid;
  while(generation===state.generation){
    state.run=run;$('searchStatus').textContent=`${progressNames[run.status]||run.status} · проверено фрагментов: ${run.processed_fragments}`;
    if(!['queued','running'].includes(run.status))break;
    await sleep(1100);if(generation!==state.generation)return;
    run=await api(`/projects/${pid}/search-runs/${run.id}`);
  }
  if(generation!==state.generation)return;
  if(run.status!=='completed'){
    $('searchStatus').textContent=`${run.cached?'Сохранённый результат · ':''}Поиск завершён не полностью. ${run.error||'Поиск прерван.'} Ниже показаны только уже проверенные источники; список может быть неполным.`;
    state.offset=0;$('sources').replaceChildren();await loadSources();await loadHistory(run.cell_id);return;
  }
  $('searchStatus').textContent=(run.cached?'Сохранённый результат · без нового запроса. ':'')+run.explanation;state.offset=0;$('sources').replaceChildren();await loadSources();await loadHistory(run.cell_id);
}
async function loadSources(){
  const rid=state.run.id,generation=state.generation;
  const data=await api(`${projectPath()}/search-runs/${rid}/sources?offset=${state.offset||0}&limit=20`);if(generation!==state.generation)return;
  $('sourceCount').textContent=data.total;
  for(const s of data.items){
    const box=element('article',undefined,'source');box.append(element('h3',s.filename));
    box.append(element('div',`Страница ${s.page}${s.sheet_number?' · Лист '+s.sheet_number:''}${s.archived?' · Архивная редакция':''}${s.revision_unknown?' · Дата редакции неизвестна':''}`,'muted'));
    if(s.value!==null)box.append(element('div',`В источнике: ${s.value}${s.unit?' '+s.unit:''}`,'candidate'));
    box.append(element('blockquote',s.quote),element('p',s.explanation,'muted'));
    const open=element('button','Открыть страницу ↗','secondary');open.onclick=()=>openSource(s).catch(error);box.append(open);$('sources').append(box);
  }
  if(!data.total)$('sources').append(element('div',state.run.status==='completed'?'Подходящих источников не найдено.':'До остановки поиска проверенные источники не были сохранены. Повторите поиск.','empty'));
  state.offset=data.next_offset;$('more').hidden=data.next_offset===null;
}
async function openSource(source){
  const path=source.url.split('#')[0].slice(base.length);const blob=await api(path,{blob:true});
  if(state.pdf)URL.revokeObjectURL(state.pdf);state.pdf=URL.createObjectURL(blob);
  $('viewerTitle').textContent=source.filename+' · стр. '+source.page;$('pdf').src=state.pdf+'#page='+source.page;$('viewer').showModal();
}
async function pollJob(id,pid){
  while(pid===state.pid){
    const job=await api(`/projects/${pid}/processing-jobs/${id}`);if(pid!==state.pid)return;
    $('jobStatus').textContent=progressNames[job.status]||job.status;await loadDocuments();
    if(!['queued','running'].includes(job.status)){
      $('process').disabled=false;if(job.error)$('jobStatus').textContent=job.error;
      if(state.checklist)await loadChecklist(state.checklist.id,true);return;
    }
    await sleep(1500);
  }
}
wire('newProject',()=>$('projectForm').hidden=!$('projectForm').hidden);
wire('showHidden',loadDocuments,'change');
wire('projectForm',async e=>{e.preventDefault();const button=e.target.querySelector('button');button.disabled=true;state.pid=null;resetCell();$('projectInfo').textContent='Создание проекта…';try{const p=await api('/projects',{method:'POST',body:JSON.stringify(Object.fromEntries(new FormData(e.target)))});e.target.reset();await loadProjects(p.id);e.target.hidden=true;}finally{button.disabled=false;}},'submit');
wire('projects',()=>openProject($('projects').value),'change');
wire('checklists',async()=>{resetCell();await loadChecklist($('checklists').value,true);},'change');
wire('documents',async()=>{ensureProject();const pid=state.pid;for(const file of $('documents').files){$('jobStatus').textContent='Загрузка: '+file.name;await api(`/projects/${pid}/documents?filename=${encodeURIComponent(file.name)}`,{method:'POST',body:file,headers:{'Content-Type':'application/octet-stream'}});if(pid===state.pid)await loadDocuments();}if(pid===state.pid)$('jobStatus').textContent='Документы загружены.';$('documents').value='';},'change');
wire('process',async()=>{ensureProject();const job=await api(`${projectPath()}/processing-jobs`,{method:'POST'});$('process').disabled=true;await pollJob(job.id,state.pid);});
async function importChecklist(data){ensureProject();const c=await api(`${projectPath()}/checklists`,{method:'POST',body:JSON.stringify(data)});const o=element('option',c.title);o.value=c.id;$('checklists').append(o);$('checklists').value=c.id;resetCell();await loadChecklist(c.id,true);}
wire('checklistFile',async()=>{await importChecklist(JSON.parse(await $('checklistFile').files[0].text()));$('checklistFile').value='';},'change');
wire('example',async()=>{ensureProject();const p=await api(projectPath());await importChecklist({title:'ТЕСТОВЫЙ черновик',works:[{original_work_name:`Контроль температуры ${p.engineering_system}`,engineering_system:p.engineering_system,parameter_label:'Температура',cells:[{column_key:'normative_parameters',value:null,unit:'°C'},{column_key:'tolerance',value:null,unit:'°C'}]}]});});
wire('saveValue',async()=>{await api(`${projectPath()}/cells/${state.cell.id}`,{method:'PATCH',body:JSON.stringify({value:$('value').value})});await loadChecklist(state.checklist.id);});
wire('confirm',async()=>{const cid=state.cell.id;await api(`${projectPath()}/cells/${cid}`,{method:'PATCH',body:JSON.stringify({value:$('value').value})});const result=await api(`${projectPath()}/cells/${cid}/confirm`,{method:'POST'});await loadChecklist(state.checklist.id);if(result.next_cell_id)await selectCell(result.next_cell_id);else{resetCell();$('current').textContent='Проход завершён';$('cellContext').textContent='Проверьте счётчики и вернитесь к пропущенным или неподтверждённым ячейкам.';}});
wire('skip',async()=>{const result=await api(`${projectPath()}/cells/${state.cell.id}/skip`,{method:'POST'});await loadChecklist(state.checklist.id);if(result.next_cell_id)await selectCell(result.next_cell_id);else{resetCell();$('current').textContent='Остались пропущенные ячейки';}});
async function sendMessage(feedback){const cid=state.cell.id,generation=++state.generation;const content=feedback==='not_useful'?'Нужного значения в найденных материалах нет.':$('message').value;const run=await api(`${projectPath()}/cells/${cid}/messages`,{method:'POST',body:JSON.stringify({content,feedback})});$('message').value='';await loadHistory(cid);if(generation===state.generation){$('sources').replaceChildren();await watchRun(run,generation);}}
wire('messageForm',async e=>{e.preventDefault();await sendMessage('clarification');},'submit');wire('notUseful',()=>sendMessage('not_useful'));
wire('more',loadSources);wire('closeViewer',()=>$('viewer').close());
wire('export',async()=>{if(!state.checklist)throw Error('Выберите чек-лист.');const blob=await api(`${projectPath()}/checklists/${state.checklist.id}/export`,{blob:true});const url=URL.createObjectURL(blob),a=element('a');a.href=url;a.download='checklist-state.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
wire('saveKey',async()=>{sessionStorage.setItem('agentApiKey',$('apiKey').value);await initialize();});
function renderModel(s){
  $('mode').textContent=s.demo?'Тестовый режим · GigaChat не подключён. Поиск показывает совпадения слов, а не проверенные моделью значения.':`GigaChat · ${s.model}${s.credentials_configured?'':' · ключ не настроен'}`;
  const known=[...$('modelChoice').options].some(o=>o.value===s.model);
  $('modelChoice').value=known?s.model:'custom';$('customModel').value=s.model;
  toggleCustomModel();$('modelStatus').textContent=`Выбрана: ${s.model}${s.demo?' (тестовый режим)':''}`;
}
function toggleCustomModel(){const custom=$('modelChoice').value==='custom';$('customModelLabel').hidden=!custom;$('customModel').disabled=!custom;$('customModel').required=custom;}
wire('modelChoice',toggleCustomModel,'change');
wire('modelForm',async e=>{
  e.preventDefault();$('saveModel').disabled=true;
  try{
    const model=$('modelChoice').value==='custom'?$('customModel').value.trim():$('modelChoice').value;
    const s=await api('/settings/model',{method:'PATCH',body:JSON.stringify({model})});
    renderModel(s);resetCell();$('modelStatus').textContent+= ' · Настройка сохранена.';
  }finally{$('saveModel').disabled=false;}
},'submit');
async function initialize(){renderModel(await api('/settings'));await loadProjects();}
initialize().catch(error);

wire('refreshSearch',async()=>{
  if(!state.cell)return;
  const cid=state.cell.id,generation=++state.generation;
  $('refreshSearch').disabled=true;
  try{const run=await api(`${projectPath()}/cells/${cid}/select?refresh=true`,{method:'POST'});if(generation===state.generation)await watchRun(run,generation);}
  finally{if(generation===state.generation)$('refreshSearch').disabled=false;}
});

async function showOverview(pid,doc,offset=0){
  const data=await api(`/projects/${pid}/document-versions/${doc.id}/overview?offset=${offset}&limit=50`);
  const body=$('overviewBody');body.replaceChildren(element('h2',doc.original_name),element('p',data.summary));
  const table=element('table'),head=element('tr');
  for(const name of ['Страница / лист','Что на листе','Обозначение','Статус'])head.append(element('th',name));table.append(head);
  for(const p of data.items){const tr=element('tr'),page=element('td'),open=element('button',`${p.pdf_page} / ${p.sheet_number||'—'}`,'secondary');
    open.onclick=()=>openSource({url:p.url,filename:doc.original_name,page:p.pdf_page}).catch(error);page.append(open);tr.append(page,element('td',p.sheet_title||'Не определено'),element('td',p.document_code||'—'),element('td',`${p.stamp_status} ${(p.warnings||[]).join('; ')}`));table.append(tr);}
  body.append(table);
  for(const [label,next] of [['Назад',offset-50],['Далее',data.next_offset]])if(next!==null&&next>=0){const b=element('button',label,'secondary');b.onclick=()=>showOverview(pid,doc,next).catch(error);body.append(b);}
  if(!$('overviewDialog').open)$('overviewDialog').showModal();
}
wire('closeOverview',()=>$('overviewDialog').close());
