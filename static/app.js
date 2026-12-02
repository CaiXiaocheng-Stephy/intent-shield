"use strict";
const $=id=>document.getElementById(id);
const state={csrf:"",ai:null,account:null,batch:null,revision:0,generating:false,executing:false,diagnostics:null};
const names={DRAFT:"待核对",CONFIRMED:"已确认 / 待执行",RUNNING:"执行中 / 可恢复",COMPLETED:"全部完成",PAUSED:"已暂停后续",REJECTED:"已拒绝并停止后续",CANCELLED:"未完成计划已取消",SETTLED:"已记账",PENDING:"尚未执行"};
const money=v=>Number(v).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;}
function notice(text,error=false){$("notice").textContent=text;$("notice").className=error?"error":"";$("notice").hidden=false;}
async function api(path,payload){
 const options={credentials:"same-origin",headers:{}};
 if(payload!==undefined){options.method="POST";options.headers={"Content-Type":"application/json","X-CSRF-Token":state.csrf};options.body=JSON.stringify(payload);}
 let response;try{response=await fetch(path,options);}catch(e){throw Error("无法连接服务器。若已经确认，请查看原批次，不要新建相同付款。");}
 let data;try{data=await response.json();}catch(e){throw Error("服务器未返回JSON，请先查看原批次状态。");}
 if(!response.ok||data.ok===false){const e=Error(data.error?.message||`HTTP ${response.status}`);e.details=data.error?.details;e.code=data.error?.code;throw e;}
 return data.data;
}
function displayValue(v){return typeof v==="string"?v:JSON.stringify(v,null,2);}
function showDiagnostics(error){
 const details=error.details;if(!details)return;
 state.diagnostics={code:error.code,message:error.message,...details};$("diagnostics-section").hidden=false;
 const origin={local_validator:"本地校验",provider:"模型服务接口",model:"模型说明"};
 $("diagnostics-summary").replaceChildren(el("b",error.message),el("p",`阶段：${details.stage||"AI调用"} · 来源：${origin[details.origin]||details.origin||"系统"} · ${details.diagnostic_id||""}`));
 const root=$("diagnostics-list");root.replaceChildren();
 (details.issues||[]).forEach((issue,i)=>{const row=el("article",undefined,"result-row");row.append(el("b",`${i+1}. ${issue.label||issue.path||"问题"}`),el("p",issue.message),el("p",`${origin[issue.origin]||"本地校验"} · ${issue.path||"—"}`,"mono"));
  if(issue.actual!==undefined)row.append(el("small","实际返回","hint"),el("pre",displayValue(issue.actual)));
  if(issue.expected!==undefined)row.append(el("small","要求 / 预期","hint"),el("pre",displayValue(issue.expected)));
  if(issue.suggestion)row.append(el("div",`怎么处理：${issue.suggestion}`,"callout"));root.append(row);
 });
 if(!(details.issues||[]).length)root.append(el("p","请核对接口配置或按页面错误提示处理。","hint"));
 const raw=details.model_output??details.provider_error??"该阶段没有取得模型正文。";$("diagnostics-raw").textContent=displayValue(raw);
}
function clearDiagnostics(){state.diagnostics=null;$("diagnostics-section").hidden=true;}
function renderFeedback(d){
 const f=d.feedback,root=$("ai-feedback");root.replaceChildren();root.hidden=!f;if(!f)return;
 if(f.model_summary){const box=el("div",undefined,"callout");box.append(el("b","模型反馈（AI建议，需核对）"),el("p",f.model_summary));if(f.model_questions?.length){const list=el("ul");f.model_questions.forEach(q=>list.append(el("li",q)));box.append(list);}root.append(box);}
 const issues=f.issues||[];
 if(issues.length){const box=el("div",undefined,"callout amber");box.append(el("b","需要补充、核对或改写的内容"));issues.forEach(item=>{const row=el("div",undefined,"feedback-item");row.append(el("b",item.label),el("p",item.message),el("p",`建议：${item.suggestion}`),el("small",item.origin==="model"?"来源：模型说明":"来源：本地检查","hint"));box.append(row);});root.append(box);}
 (d.normalizations||[]).forEach(n=>root.append(el("p",`${n.path}：${n.message}`,"hint")));
 if(!f.model_summary&&!issues.length)root.append(el("p","未发现已知缺失条件，请继续逐项核对原话和计划。","hint"));
}
function updateAI(){
 const ai=$("mode").value==="ai",root=$("ai-status");root.replaceChildren();$("consent-row").hidden=!ai;
 if(ai)root.append(el("b",state.ai?.configured?`已填写模型配置：${state.ai.model}`:"AI尚未配置"),el("p",state.ai?.message||"正在读取配置…"),el("p","接口成功与否以实际生成结果为准；AI失败不会自动切换手工模式。"));
 else root.append(el("b","手工模式 · 不调用AI"),el("p","请自行添加所有付款计划并填写授权条件。这里的计划不会标记成AI识别结果。"));
 $("generate").disabled=state.generating||state.executing||(ai&&(!state.ai?.configured||!$("ai-consent").checked));
}
function invalidate(){state.revision++;$("ai-consent").checked=false;updateAI();if(state.batch?.status==="DRAFT"){state.batch=null;$("review-section").hidden=true;$("plan-count").textContent="—";}}
async function refresh(){
 const s=await api("/api/state");state.account=s.account;$("balance").textContent=money(s.account.balance);renderHistory(s.batches);
 if(state.batch&&state.batch.status!=="DRAFT")renderBatch(await api(`/api/batches/${encodeURIComponent(state.batch.id)}`));
}
function renderHistory(items){const root=$("history");root.replaceChildren();if(!items.length){root.append(el("p","尚无批次。先生成计划，核对后再确认。","hint"));return;}
 items.forEach(item=>{const row=el("div",undefined,"history-row"),left=el("div"),button=el("button","查看批次","secondary");button.type="button";left.append(el("b",`${names[item.status]||item.status} · 已用 ${money(item.used)} MOP`),el("div",item.id,"mono"),el("small",item.created_at,"hint"));button.addEventListener("click",()=>loadBatch(item.id));row.append(left,button);root.append(row);});
}
async function loadBatch(id){if(state.executing){notice("正在执行当前确认批次，请稍候。");return;}try{renderBatch(await api(`/api/batches/${encodeURIComponent(id)}`));$("review-section").scrollIntoView({behavior:"smooth",block:"start"});}catch(e){notice(e.message,true);}}
function addPlanRow(plan){
 const tr=el("tr");tr.dataset.planId=plan.id;const number=el("td"),payee=el("td"),amount=el("td"),reference=el("td");
 number.append(el("b",`计划 ${$("plan-inputs").children.length+1}`),el("small",plan.evidence||"手工添加"));
 for(const [key,parent] of [["payee",payee],["amount",amount],["reference",reference]]){
  const input=el("input");input.dataset.field=key;input.setAttribute("aria-label",`计划${$("plan-inputs").children.length+1}${{payee:"收款人",amount:"金额",reference:"账单标识"}[key]}`);input.value=plan[key]??"";
  if(key==="amount"){input.type="number";input.min="0.01";input.max="1000000000";input.step="0.01";}else input.maxLength=200;
  input.required=key!=="reference";
  const hint=el("small",plan.field_evidence?.[key]?`原话：${plan.field_evidence[key]}`:key==="reference"?"不同账单可填不同月份/编号":"未提取，请填写");
  input.addEventListener("input",()=>{$("accepted").checked=false;hint.textContent="已人工补全或修改，请核对。";updateReview();});parent.append(input,hint);
 }
 tr.append(number,payee,amount,reference);$("plan-inputs").append(tr);if(plan.issue)number.append(el("small",plan.issue));
}
function formPlans(){return [...$("plan-inputs").children].map(row=>{const p={id:row.dataset.planId};for(const key of ["payee","amount","reference"])p[key]=row.querySelector(`[data-field="${key}"]`).value.trim();return p;});}
function confirmation(){return {accepted:$("accepted").checked,plans:formPlans(),constraints:{total_budget:$("total-budget").value,min_balance:$("min-balance").value,valid_days:Number($("valid-days").value)}};}
function updateReview(){
 if(!state.batch||state.batch.status!=="DRAFT")return;
 const plans=formPlans(),total=plans.reduce((sum,p)=>sum+(Number.isFinite(Number(p.amount))?Math.round(Number(p.amount)*100):0),0)/100;
 $("planned-total").textContent=money(total);$("plan-count").textContent=plans.length;
 const after=Number(state.account?.balance||0)-total;$("projected-balance").textContent=`按当前余额估算，全部成功后剩余 ${money(after)} MOP`;
 const blocked=state.batch.draft.blocking_issues.length>0;
 const invalid=!plans.length||[...$("confirm-form").querySelectorAll("input:not([type=checkbox])")].some(n=>!n.checkValidity()||(n.required&&!n.value.trim()));
 const over=total>Number($("total-budget").value||0);
 $("accept-label").textContent=`我已核对全部需求、${plans.length}笔付款计划、顺序和条件，授权系统在本次确认后自动执行模拟付款。`;
 $("readiness").textContent=blocked?"原话含不能执行的条件，请修改并重新生成。":invalid?"请补全每笔收款人、金额及全部授权条件。":over?"计划合计超出本批预算，请修改后核对。":!$("accepted").checked?"字段已填写，请核对原话、需求数量和每笔计划，再勾选一次确认。":"已勾选确认，点击后立即逐笔执行模拟付款。";
 $("confirm").disabled=state.executing||blocked||invalid||over||!$("accepted").checked;
}
function renderBatch(b){
 clearDiagnostics();state.batch=b;$("review-section").hidden=false;$("batch-id").textContent=b.id;$("batch-status").textContent=names[b.status]||b.status;$("raw-json").textContent=JSON.stringify(b,null,2);
 $("plan-count").textContent=b.confirmation?b.plans.length:b.draft.plans.length;$("paid-count").textContent=b.paid_count;$("batch-used").textContent=money(b.used);
 const d=b.draft,provenance=$("provenance");provenance.replaceChildren();
 if(d.parser==="ai-batch-v1")provenance.append(el("b",`AI识别 ${d.requirement_count} 项需求 → ${d.payment_plan_count} 笔付款计划`),el("p",`其中 ${d.excluded_count} 项明确不付款。模型：${d.ai.configured_model} · 提示词：${d.ai.prompt_version} · ${d.ai.latency_ms} ms`),el("p","请对照原话核对数量和条件；模型可能漏提或误解，证据检查不能代替客户确认。"));
 else provenance.append(el("b","手工计划 · 未调用AI"),el("p","添加每笔付款并填写所有条件后，一次确认。"));
 $("original-text").textContent=d.source_text;const reqs=$("requirements");reqs.replaceChildren();d.requirements.forEach((r,i)=>{const item=el("div",undefined,"req");item.append(el("b",`${i+1} · ${{payment:"付款需求",excluded:"明确不付款",unsupported:"暂不支持"}[r.kind]}`),el("p",r.evidence));if(r.issue)item.append(el("p",r.issue,"hint"));reqs.append(item);});
 const issues=$("issues");issues.replaceChildren();d.blocking_issues.forEach(x=>issues.append(el("div",x.message,"callout amber")));d.warnings.forEach(x=>issues.append(el("p",x,"hint")));renderFeedback(d);
 const isDraft=b.status==="DRAFT";$("confirm-form").hidden=!isDraft;$("confirmed-summary").hidden=isDraft;
 if(isDraft){$("plan-inputs").replaceChildren();d.plans.forEach(addPlanRow);$("add-plan").hidden=d.parser!=="manual";$("total-budget").value=d.constraints.total_budget??"";$("min-balance").value=d.constraints.min_balance??"";$("valid-days").value=d.constraints.valid_days??"";
  for(const [key,id] of [["total_budget","budget-evidence"],["min_balance","floor-evidence"],["valid_days","days-evidence"]])$(id).textContent=d.constraint_evidence[key]?`原话：${d.constraint_evidence[key]}`:"原话未明确，请填写并核对";
  $("accepted").checked=false;updateReview();
 }else{const box=$("confirmed-summary");box.replaceChildren(el("b",`本批已明确确认 · ${b.plans.length}笔计划`),el("p",`预算 ${money(b.confirmation?.constraints.total_budget||0)} MOP · 最低保留 ${money(b.confirmation?.constraints.min_balance||0)} MOP · 有效至 ${b.valid_until||"—"}`),el("p",`确认指纹 ${b.confirmation_hash||"—"}`,"mono"));}
 $("resume").hidden=!["CONFIRMED","RUNNING"].includes(b.status);$("cancel").hidden=["COMPLETED","CANCELLED"].includes(b.status);renderResults(b);
}
function renderResults(b){
 $("results-section").hidden=!b.confirmed_at;if(!b.confirmed_at)return;
 $("result-status").textContent=names[b.status]||b.status;$("result-summary").replaceChildren(el("b",`已记账 ${b.paid_count}/${b.plans.length} 笔 · 已用 ${money(b.used)} MOP`),el("p",b.status==="COMPLETED"?"本批全部完成。再次查看或重试同批次不会重复扣款。":b.status==="RUNNING"||b.status==="CONFIRMED"?"部分计划尚未执行，可恢复同一已确认批次；无需再次授权。":"已停止执行。成功付款保留；暂停、拒绝和未执行项未扣款。调整条件须新建批次，并仅填写未付款部分。"));
 const root=$("results");root.replaceChildren();b.plans.forEach((p,i)=>{const row=el("article",undefined,"result-row"),head=el("div",undefined,"result-title");head.append(el("b",`${i+1}. ${p.payee} · ${money(p.amount)} MOP`),el("span",names[p.status]||p.status,`status-${p.status}`));row.append(head,el("p",p.reference?`账单识别：${p.reference}`:"未填写账单识别信息","hint"),el("p",p.request_id,"mono"));
  if(p.result){row.append(el("p",p.result.reason),el("p",`该笔记录余额：${money(p.result.balance_before)} → ${money(p.result.balance_after)} MOP`));const details=el("details"),summary=el("summary","查看逐项核验"),list=el("ul",undefined,"check-list");(p.result.checks||[]).forEach(c=>list.append(el("li",`${c.status==="pass"?"✓":"!"} ${c.label}：${c.detail}`)));details.append(summary,list);row.append(details);}
  else row.append(el("p",p.status==="CANCELLED"?"已取消，未扣款。":"前序停止或执行尚未到达此项，未扣款。","hint"));root.append(row);
 });
}
async function runConfirmed(action){
 if(state.executing||!state.batch)return;state.executing=true;$("confirm").disabled=true;updateAI();const id=state.batch.id;
 notice("正在按顺序执行已确认计划。无需逐笔点击，请保留当前批次编号。");
 try{const b=await action(id);renderBatch(b);await refresh();notice(b.status==="COMPLETED"?"全部计划完成；重复提交同批次不会再次扣款。":"批次执行已停止或暂停，请核对每笔结果。",!["COMPLETED","CONFIRMED","RUNNING"].includes(b.status));}
 catch(e){try{renderBatch(await api(`/api/batches/${encodeURIComponent(id)}`));await refresh();}catch(_){}notice(e.message,true);}
 finally{state.executing=false;updateAI();updateReview();}
}
$("source").addEventListener("input",invalidate);$("mode").addEventListener("change",invalidate);$("ai-consent").addEventListener("change",updateAI);
$("source-form").addEventListener("submit",async e=>{e.preventDefault();if($("generate").disabled)return;state.revision++;const revision=state.revision;
 const data={text:$("source").value,mode:$("mode").value,external_processing_accepted:$("ai-consent").checked};clearDiagnostics();state.generating=true;updateAI();$("generate").textContent="正在生成全部计划…";state.batch=null;$("review-section").hidden=true;$("results-section").hidden=true;
 try{const b=await api("/api/batches",data);if(revision!==state.revision){notice("等待期间输入已改变，旧结果未作为当前计划展示。请重新生成。");return;}renderBatch(b);await refresh();notice(b.draft.blocking_issues.length?"存在不能执行的条件，请改写原话。":"计划草案已生成，尚未授权或付款。请逐项核对。",b.draft.blocking_issues.length>0);}
 catch(e){if(revision!==state.revision){notice("等待期间输入已改变，旧输入的错误未作为当前诊断展示。请重新生成。");return;}showDiagnostics(e);notice(e.message,true);}finally{state.generating=false;$("generate").textContent="识别需求并生成计划";updateAI();}});
$("add-plan").addEventListener("click",()=>{if(!state.batch||state.batch.draft.parser!=="manual")return;if($("plan-inputs").children.length>=20){notice("最多20笔计划。",true);return;}addPlanRow({id:"manual-"+crypto.randomUUID(),payee:"",amount:"",reference:""});$("accepted").checked=false;updateReview();});
for(const [id,evidence] of [["total-budget","budget-evidence"],["min-balance","floor-evidence"],["valid-days","days-evidence"]])$(id).addEventListener("input",()=>{$("accepted").checked=false;$(evidence).textContent="已人工补全或修改，请核对。";updateReview();});
$("accepted").addEventListener("change",updateReview);
$("confirm-form").addEventListener("submit",e=>{e.preventDefault();if($("confirm").disabled)return;const snapshot=confirmation();runConfirmed(id=>api(`/api/batches/${encodeURIComponent(id)}/confirm`,snapshot));});
$("resume").addEventListener("click",()=>runConfirmed(id=>api(`/api/batches/${encodeURIComponent(id)}/resume`,{})));
$("cancel").addEventListener("click",async()=>{if(!state.batch||!confirm("取消本批尚未完成的计划？已经成功的模拟付款保留。"))return;try{renderBatch(await api(`/api/batches/${encodeURIComponent(state.batch.id)}/cancel`,{accepted:true}));await refresh();notice("未完成计划已取消，已成功付款保留。");}catch(e){notice(e.message,true);}});
$("refresh").addEventListener("click",()=>refresh().catch(e=>notice(e.message,true)));
$("export").addEventListener("click",async()=>{if(!state.batch)return;try{const response=await fetch(`/api/batches/${encodeURIComponent(state.batch.id)}/export`,{credentials:"same-origin"});if(!response.ok)throw Error("导出失败，请刷新后重试。");const url=URL.createObjectURL(await response.blob()),a=el("a");a.href=url;a.download="intent-shield-batch.json";document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){notice(e.message,true);}});
$("download-diagnostics").addEventListener("click",()=>{if(!state.diagnostics)return;const blob=new Blob([JSON.stringify(state.diagnostics,null,2)],{type:"application/json"}),url=URL.createObjectURL(blob),a=el("a");a.href=url;a.download="intent-shield-diagnostics.json";document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);});
async function start(){try{const s=await api("/api/session");state.csrf=s.csrf_token;state.ai=s.ai;$("mode").value=s.default_mode;updateAI();await refresh();}catch(e){notice(e.message,true);}}
start();
