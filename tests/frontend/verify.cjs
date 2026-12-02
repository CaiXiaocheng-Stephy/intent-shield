// jsdom执行真实页面JS并访问真实Flask HTTP；不等同于Chrome视觉验收。
const {JSDOM,VirtualConsole}=require('jsdom');
const assert=require('node:assert/strict');
(async()=>{
 const url=process.argv[2],scenario=process.argv[3],errors=[],vc=new VirtualConsole();vc.on('jsdomError',e=>errors.push(e.message));
 let dom;const html=await(await fetch(url)).text();dom=new JSDOM(html,{url,runScripts:'dangerously',resources:'usable',virtualConsole:vc,beforeParse(w){
  w.fetch=async(path,opt={})=>{const target=new URL(path,url).href;const headers={...(opt.headers||{}),Cookie:dom.cookieJar.getCookieStringSync(target)};const r=await fetch(target,{...opt,headers});for(const c of r.headers.getSetCookie())dom.cookieJar.setCookieSync(c,target);return r;};
  w.confirm=()=>true;w.HTMLElement.prototype.scrollIntoView=()=>{};
 }});
 const w=dom.window,$=id=>w.document.getElementById(id);
 async function wait(fn,label){const end=Date.now()+8000;while(Date.now()<end){if(fn())return;await new Promise(r=>setTimeout(r,20));}throw Error('Timeout '+label);}
 const input=(id,value)=>{$(id).value=value;$(id).dispatchEvent(new w.Event('input',{bubbles:true}));};
 const agree=()=>{$('accepted').checked=true;$('accepted').dispatchEvent(new w.Event('change'));};
 const consent=()=>{$('ai-consent').checked=true;$('ai-consent').dispatchEvent(new w.Event('change'));};
 await wait(()=>$('balance').textContent!=='—','startup');assert.equal($('mode').value,'ai');assert($('generate').disabled);consent();$('generate').click();
 if(scenario==='diagnostics'){
  await wait(()=>!$('diagnostics-section').hidden,'diagnostics displayed');assert($('review-section').hidden);
  const text=$('diagnostics-list').textContent;assert(text.includes('requirements[1].amount.value'));assert(text.includes('constraints.valid_days.value'));assert(text.includes('9999'));assert(text.includes('怎么处理'));assert($('diagnostics-raw').textContent.includes('9999'));
  assert.equal($('balance').textContent,'5,000.00');assert.equal($('diagnostics-list').children.length,2);assert.equal(errors.length,0,errors.join('\n'));console.log(JSON.stringify({scenario,dom_integration:'passed',multiple_precise_errors:true,errors}));dom.window.close();return;
 }
 await wait(()=>!$('review-section').hidden&&!$('generate').disabled,'generated');assert.equal($('plan-inputs').children.length,3);assert($('provenance').textContent.includes('AI识别 3 项需求 → 3 笔付款计划'));assert($('confirm').disabled);
 if(scenario==='feedback'){
  assert(!$('ai-feedback').hidden);const text=$('ai-feedback').textContent;assert(text.includes('模型反馈'));assert(text.includes('付款后至少要保留多少澳门元'));assert(text.includes('不代表你没有提供'));assert($('confirm').disabled);input('min-balance','3000');
 }
 if(scenario==='missing'){
  assert.equal($('total-budget').value,'');assert.equal($('valid-days').value,'');assert.equal($('plan-inputs').querySelector('[data-field="amount"]').value,'');agree();assert($('confirm').disabled);
  input('total-budget','1000');input('min-balance','3000');input('valid-days','1');const n=$('plan-inputs').querySelector('[data-field="amount"]');n.value='500';n.dispatchEvent(new w.Event('input',{bubbles:true}));assert(!$('accepted').checked);
 }
 if(scenario==='failure'){
  input('source','BAD_JSON');assert($('review-section').hidden);consent();$('generate').click();await wait(()=>$('notice').textContent.includes('JSON'),'bad JSON notice');assert($('review-section').hidden);assert.equal($('balance').textContent,'5,000.00');
  $('mode').value='manual';$('mode').dispatchEvent(new w.Event('change'));$('generate').click();await wait(()=>!$('review-section').hidden,'manual draft');assert($('provenance').textContent.includes('未调用AI'));assert.equal($('plan-inputs').children.length,0);
  $('add-plan').click();const row=$('plan-inputs').children[0];for(const [k,v]of Object.entries({payee:'电费',amount:'500',reference:'手工账单001'})){const n=row.querySelector(`[data-field="${k}"]`);n.value=v;n.dispatchEvent(new w.Event('input',{bubbles:true}));}
  input('total-budget','500');input('min-balance','3000');input('valid-days','1');agree();$('confirm').click();await wait(()=>$('balance').textContent==='4,500.00','manual executed');assert.equal($('paid-count').textContent,'1');
 }else{
  agree();assert(!$('confirm').disabled);const id=$('batch-id').textContent;$('confirm').click();
  const expected=scenario==='pause'?'3,100.00':'4,150.00';await wait(()=>$('balance').textContent===expected,'automatic payment');
  assert($('confirm-form').hidden);assert.equal($('results').children.length,3);
  if(scenario==='pause'){
   assert.equal($('paid-count').textContent,'1');assert($('results').textContent.includes('尚未执行'));assert($('resume').hidden);$('cancel').click();await wait(()=>$('batch-status').textContent.includes('取消'),'cancel pending');assert.equal($('balance').textContent,'3,100.00');
  }else{
   assert.equal($('paid-count').textContent,'3');assert($('batch-status').textContent.includes('全部完成'));
   const session=await(await w.fetch('/api/session')).json();const payload={accepted:true,plans:[{id:'req-1',payee:'CEM电费',amount:'500',reference:''},{id:'req-2',payee:'澳门自来水',amount:'200',reference:''},{id:'req-3',payee:'CTM网络费',amount:'150',reference:''}],constraints:{total_budget:'1000',min_balance:'3000',valid_days:1}};
   const replay=await(await w.fetch(`/api/batches/${id}/confirm`,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':session.data.csrf_token},body:JSON.stringify(payload)})).json();assert(replay.data.confirmation_replayed);$('refresh').click();await wait(()=>$('balance').textContent==='4,150.00','replay balance');
  }
 }
 assert.equal(errors.length,0,errors.join('\n'));console.log(JSON.stringify({scenario,dom_integration:'passed',actual_http:true,errors}));dom.window.close();
})().catch(e=>{console.error(e);process.exit(1);});
