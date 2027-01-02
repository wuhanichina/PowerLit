const $=id=>document.getElementById(id);
const notice=$('notice'), actions=$('actions');
const allowed=['https://chatgpt.com/connector_platform_oauth_redirect',
 'https://www.cursor.com/agents/mcp/oauth/callback','https://www.cursor.com/bot/mcp/oauth/callback',
 'http://localhost:8787/callback','http://127.0.0.1:8787/callback'];
let appName='ChatGPT';
const handle=new URLSearchParams(location.hash.slice(1)).get('connect');
const display=ts=>ts?new Date(ts*1000).toLocaleString('zh-CN',{hour12:false}):'尚未使用';
function el(tag,text,css=''){
 const n=document.createElement(tag);
 n.textContent=text;n.className=css;
 return n;
}
function button(label,fn,css=''){
 const b=el('button',label,css);
 b.type="button";
 b.onclick=()=>run(fn);
 return b;
}
const messages={
 bad_code:'请核对这位成员的四位英文申请码。',
 invalid_login:'账号或密码不正确，请重试。',
 not_active:'该账号未获批准或已被撤销，请联系管理员。',
 unavailable_login:'这个账号暂不可用，请换一个账号或直接登录。',
 invalid_request:'请检查填写的内容，或刷新页面查看最新状态。',
 busy:'请求过于频繁，请稍后再试。'
};
async function api(action,options={}){
 const r=await fetch('owner',{method:'POST',credentials:'same-origin',cache:'no-store',
  headers:{'Content-Type':'application/json','X-PowerLit':'v1'},body:JSON.stringify({action,...options})});
 if(!r.ok){
  if(r.status===429)throw Error('busy');
  const reason=(await r.json()).error;
  if(Object.prototype.hasOwnProperty.call(messages,reason))throw Error(reason);
  if(reason==='reader_client_denied'||reason==='review_required')throw Error(reason);
  throw Error(String(r.status));
 }
 return r.json();
}
let busy=false;
async function run(fn){
 if(busy)return;
 busy=true;
 const controls=actions.querySelectorAll('button');
 controls.forEach(b=>b.disabled=true);
 try{await fn()}
 catch(e){
  if(Object.prototype.hasOwnProperty.call(messages,e.message)){
   notice.textContent=messages[e.message];
   notice.scrollIntoView({block:'nearest'});
   return;
  }
  actions.replaceChildren();
  if(e.message==='reader_client_denied'){
   notice.textContent='成员仅支持 ChatGPT 连接。';
   actions.append(button('退出成员登录',logout));
  }else if(e.message==='review_required'){
   notice.textContent='登录账户已变化，请重新核对授权。';
   actions.append(button('重新核对',load));
  }else if(e.message==='403'){
   signIn(false);

  }else if(e.message==='410'){
   notice.textContent='这次连接申请已使用或超时。请从客户端的 PowerLit 设置重新发起。';
  }else{
   notice.textContent='未能确认操作结果。请先刷新查看当前状态。';
   actions.append(button('刷新',load,'primary'));
  }
 }finally{busy=false;controls.forEach(b=>b.disabled=false)}
}
async function choose(action){
 const r=await api(action,{request:handle,confirm:action==='approve'});
 const url=new URL(r.redirect);
 if(!allowed.includes(url.origin+url.pathname)||url.username||url.password||url.hash)throw Error();
 actions.replaceChildren();
 notice.textContent='正在返回 '+appName+'…';
 location.replace(url.href);
}
function approve(){
 const reader=identity.role==='trusted_reader';
 $('title').textContent='允许 '+appName+' 查阅'+(reader?'获准的共享文献':'个人文献库')+'？';
 $('lead').textContent=identityText()+(reader?' · 只读，不含管理员私有文献':' · 只读');
 notice.textContent='';
 const row=el('div','','row');
 row.append(button('允许只读访问 →',()=>choose('approve'),'primary'),button('取消',()=>choose('deny')));
 actions.replaceChildren(el('h2',appName+' 将获得以下权限'),
  el('p','在获准的文献库内检索题录和正文，分页列出全部题录，按论文版本分批读取全文，查看原文片段、上下文和出处。所查内容会返回给 '+appName+'。'+(appName==='Grok Bot'?'同账号下的其他 Bot 也可能使用此连接。':'')),
  el('p','这项连接没有写入权限，不能修改文献、查阅研究草稿、向助手分派任务或发布讨论。'),
  el('p',reader?'获批的阅读权限长期有效，直至管理员撤销。连接连续 180 天未续期会失效，重新连接无需再次审批。':'连接会自动续期，连续 180 天未续期将失效。你可随时在本页撤销。','eyebrow'),row);
}
function list(rows,done=false){
 notice.textContent=done?'已撤销该连接。':rows.length?'':'尚无有效连接。请从相应客户端中打开 PowerLit 并连接。';
 actions.replaceChildren();
 if(identity.role==='owner')actions.append(button('成员管理',manage,'primary'));
 for(const row of rows){
  const card=el('article','');
  const revoke=()=>{const box=el('div','','row');
   box.append(button('确认撤销',async()=>list((await api('revoke',{id:row.id,confirm:true})).connections,true),'danger'),
              button('取消',load));
   card.replaceChildren(el('h2','撤销 '+label+' 的只读授权？'),el('p','授权时间　'+display(row.issued)),
    el('p','撤销后，此连接无法继续取文。工作台的自动讨论和已保存的研究记录不受影响。'),box);
  };
  const label=row.label||row.app;
  card.append(el('h2',label+'　·　只读'),el('p','授权时间　'+display(row.issued)),
   el('p','最近使用　'+display(row.last_used)),el('p','已调用 '+row.calls+' 次，已续期 '+row.rotations+' 次。'),
   el('p','最近续期　'+(row.last_rotated?display(row.last_rotated):'尚未续期')),el('small','下次续期前有效至 '+display(row.deadline)),el('div',''),button('撤销连接',revoke,'danger'));
  actions.append(card);
 }
 actions.append(button('刷新',load));
 if(identity.role==='trusted_reader')actions.append(button('退出成员登录',logout));
 else actions.append(el('p','Claude Code 和 Gemini 的设备授权到期或撤销后，须分别重新登记。','eyebrow'),button('退出本机登录',logout));
}
let identity;
const identityText=()=>identity.role==='trusted_reader'?'成员 · 获准共享的文献':'管理员 · 个人文献库';

function heading(title,lead,message=''){
 $('title').textContent=title;
 $('lead').textContent=lead;
 notice.textContent=message;
 actions.replaceChildren();
}
function field(label,id,kind,autocomplete,min,max,hint){
 const box=el('label',label);
 const input=el('input','');
 input.type=kind;
 input.name=id;
 input.autocomplete=autocomplete;
 input.minLength=min;
 input.maxLength=max;
 input.required=true;
 input.spellcheck=false;
 input.placeholder=hint;
 box.append(input);
 return {box,input};
}
function signIn(register=false,loginValue=''){
 identity=null;
 heading(register?'注册成员账号':'成员登录',
  '每人使用自己的账号。管理员批准后即可只读访问获准共享的文献，长期有效，直至管理员撤销。',
  handle?'登录后继续确认本次连接。':'');
 const form=el('form','');
 form.method='post';
 const name=field('姓名','name','text','name',1,36,'供管理员核实身份');
 const login=field('账号','login','text','username',4,48,'4–48 位英文字母、数字、点、下划线或短横线');
 login.input.pattern='[A-Za-z0-9._\\-]{4,48}';
 login.input.autocapitalize='none';
 login.input.value=loginValue;
 const password=field('密码','password','password',register?'new-password':'current-password',10,128,'10–128 个字符');
 if(register)form.append(name.box);
 const submit=el('button',register?'注册并获取申请码':'登录','primary');
 submit.type='submit';
 form.append(login.box,password.box,submit);
 form.onsubmit=e=>{
  e.preventDefault();
  return run(async()=>{
   const info={login:login.input.value.trim(),password:password.input.value};
   if(register)info.name=name.input.value.trim();
   const result=await api(register?'register':'login',info);
   password.input.value='';
   if(result.pending)return awaitingApproval(result);
   if(result.ok!==true)throw Error('invalid_request');
   await load();
  });
 };
 actions.append(form,
  button(register?'已有账号，去登录':'首次使用，注册账号',()=>signIn(!register,login.input.value)),
  button('管理员登录',ownerSignIn),
  el('p','浏览器登录保留 7 天。重新登录不需要重新审批。','eyebrow'));
}
function awaitingApproval(info){
 if(!/^[A-Z]{4}$/.test(info.code))throw Error('invalid_request');
 heading('等待管理员审批','请私下把姓名、账号和四位申请码告诉管理员。无需提供密码。申请码 24 小时有效，过期后重新登录可获取新码。');
 actions.append(el('p',info.name+' · '+info.login),el('code',info.code,'letters'),
  el('p','获批后请重新登录。如果原连接申请已超时，从 ChatGPT 重新点击连接即可。'),
  button('返回登录',()=>signIn(false,info.login),'primary'));
}
async function ownerSignIn(){
 const x=await api('start');
 heading('管理员登录','请在已获准的电脑上打开 PowerLit 登录确认，只输入本人当前浏览器显示的管理员配对码。',
  '配对码 5 分钟内有效。成员申请请在登录后进入「成员管理」审批。');
 actions.append(el('code',x.code,'letters'),button('已确认，继续',async()=>{
  if((await api('finish')).ok)await load();
  else notice.textContent='尚未确认，请核对管理员配对码。';
 },'primary'),button('返回成员登录',()=>signIn()));
}
const statuses={pending:'待审批',active:'已批准',revoked:'已撤销',rejected:'已拒绝'};
async function manage(){
 members(await api('members'));
}
function members(data,message=''){
 const pending=data.members.filter(r=>r.status==='pending').length;
 heading('成员管理','请核对申请人的姓名、账号和四位申请码。只批准本人已确认的申请。',
  message||('待审批 '+pending+' 人 · 已批准 '+data.members.filter(r=>r.status==='active').length+' 人'));
 actions.append(button('我的连接',load),button('刷新名单',manage));
 for(const r of [...data.members].sort((a,b)=>Number(b.status==='pending')-Number(a.status==='pending')||b.created-a.created)){
  const card=el('article','');
  const caption=r.name+' · '+r.login;
  const row=el('div','','row');
  const post=async(action,msg,params={})=>{
   members(await api(action,{id:r.id,confirm:true,...params}),msg+'　'+caption);
  };
  function confirmChoice(reject){
   const title=reject?'拒绝申请':'撤销阅读权限';
   const consequence=reject?'该账号将无法获得阅读权限。':'阅读权限、登录会话和全部 PowerLit 连接都将失效，旧连接不会自动恢复。';
   const choice=el('div','','row');
   choice.append(button('确认'+title,()=>post(reject?'reject':'withdraw',reject?'已拒绝':'已撤销'),'danger'),button('取消',manage));
   card.replaceChildren(el('h2',title+'？'),el('p',caption),el('p',consequence),choice);
  }
  card.append(el('small',(statuses[r.status]||'状态未知')+' · '+display(r.created)),el('h2',caption));
  if(r.status==='pending'){
   const code=field('四位申请码','code','text','off',4,4,'不区分大小写');
   code.input.autocapitalize='characters';
   code.input.className='verify';
   card.append(code.box);
   row.append(button('批准长期只读',()=>{
    const value=code.input.value.trim();
    if(!/^[A-Za-z]{4}$/.test(value))throw Error('bad_code');
    return post('accept','已批准',{code:value.toUpperCase()});
   },'primary'),button('拒绝申请',()=>confirmChoice(true),'danger'));
  }else if(r.status==='active'){
   row.append(button('撤销阅读权限',()=>confirmChoice(false),'danger'));
  }
  card.append(row);
  actions.append(card);
 }
}
async function logout(){await api('logout');signIn()}
async function load(){
 identity=handle?await api('review',{request:handle}):await api('list');
 if(handle){
  appName=identity.client;approve();
  if(identity.role==='trusted_reader')actions.append(button('退出成员登录',logout));
 }else{
  $('title').textContent='PowerLit 访问权限';
  $('lead').textContent=identityText();
  list(identity.connections);
 }
}
run(load);
