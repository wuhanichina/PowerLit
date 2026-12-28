const test = require("node:test")
const assert = require("node:assert/strict")
const drain = require("./peer_queue.js")

function fixture() {
  const jobs = ["a", "b"].map(mid => ({mid, binding:"generation1"}))
  const host = {
    jobs, sent:[], busy:true,
    async pending() { return jobs.filter(j => !j.reply) },
    async inspect(target,j) {
      return {target,binding:j.binding,idle:!host.busy,received:!!j.turnId,reply:j.observed}
    },
    async reserve(t,j) {
      if (j.reserved) return false
      j.reserved=true
      return true
    },
    async send(threadId,j) {
      host.sent.push(j.mid)
      host.busy=true
      return {threadId,turnId:"turn-"+j.mid}
    },
    async record(t,j,id) {j.turnId=id},
    async deliver(t,j,r) {j.reply=r.value},
    async wait() {
      host.busy=false
      for(const j of jobs) if(j.turnId)
        j.observed={turnId:j.turnId,mid:j.mid,value:"answer-"+j.mid}
    }
  }
  return host
}

test("unrelated turn finishes, two workers drain once", async()=>{
 const h=fixture()
 await Promise.all([drain(h,"target"),drain(h,"target")])
 assert.deepEqual(h.sent,["a","b"])
 assert.deepEqual(h.jobs.map(j=>j.reply),["answer-a","answer-b"])
 assert.equal(await drain(h,"target"),"drained")
})

test("uncertain send is reconciled, never replayed",async()=>{
 const h=fixture(), send=h.send
 h.send=async(t,j)=>{await send(t,j);throw Error("lost receipt")}
 await assert.rejects(drain(h,"target"),/lost receipt/)
 h.send=send
 assert.equal(await drain(h,"target",3),"pending")
 h.jobs[0].observed={mid:"a",turnId:"late",value:"answer-a"}
 assert.equal(await drain(h,"target"),"drained")
 assert.deepEqual(h.sent,["a","b"])
})

test("mismatched turn and binding cannot complete a request",async()=>{
 const h=fixture()
 h.jobs.pop()
 h.jobs[0].turnId="t"
 h.jobs[0].reserved=true
 h.jobs[0].observed={mid:"a",turnId:"wrong",value:"incorrect"}
 h.wait=async()=>{}
 assert.equal(await drain(h,"target",3),"pending")
 h.inspect=async()=>({binding:"replaced",target:"target"})
 await assert.rejects(drain(h,"target"),/binding/)
 assert.deepEqual(h.sent,[])
})

test("restart: pending B survives A, late ack and repeated scans", async()=>{
 const fs=require("node:fs"), path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"relay-"))
 const transport={binding:()=>"project:1", sent:[], async inspect(target,mid,turnId){
   return {target,idle:!this.sent.length||!!this.ready,received:!!turnId,reply:turnId&&this.ready?{mid,turnId,value:mid+"-answer"}:null}
 },async send(threadId,mid){this.sent.push(mid);return {threadId,turnId:"id-"+mid}}}
 const start=()=>require("./peer_host.js")({box,target:"original",ids:["A","B","A"],binding:"project:1",transport,delay:1})
 try{
  for(const mid of ["A","B"]){
   const dir=path.join(box,"live",mid)
   fs.mkdirSync(dir,{recursive:true})
   fs.writeFileSync(path.join(dir,"request"),JSON.stringify({binding:"project:1",value:mid}))
  }
  assert.equal(await start()(2),"pending")
  assert.deepEqual(transport.sent,["A"])
  transport.ready=true
  assert.equal(await start()(6),"drained")
  assert.equal(await start()(1),"drained")
  assert.deepEqual(transport.sent,["A","B"])
 }finally{fs.rmSync(box,{recursive:true,force:true})}
})

test("late return wakes idle sender once, survives restart and waits for ack", async()=>{
 const fs=require("node:fs"), path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"wake-"))
 const binding="bound", dir=path.join(box,"live","A")
 const put=(key,value)=>fs.writeFileSync(path.join(dir,key),JSON.stringify({binding,value}))
 let idle=false, count=0
 const transport={binding:()=>binding,receiver:async()=>({binding,idle}),
  async wake(b,ids){assert.equal(b,binding);assert.deepEqual(ids,["A"]);count++;return {id:"n",binding}}}
 const start=()=>require("./peer_host.js")({box,target:"original",ids:["A"],binding,transport,delay:1,wakeAfter:0})
 try {
  fs.mkdirSync(dir,{recursive:true})
  put("request","q");put("claim",true);put("reply","late")
  assert.equal(await start()(1),"awaiting-ack")
  assert.equal(count,0)
  idle=true
  assert.equal(await start()(2),"awaiting-ack")
  assert.equal(await start()(1),"awaiting-ack")
  assert.equal(count,1)
  put("ack",true)
  assert.equal(await start()(1),"acknowledged")
 }finally{fs.rmSync(box,{recursive:true,force:true})}
})

test("busy receiver and delayed ack do not block another target request", async()=>{
 const fs=require("node:fs"),path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"relay-"))
 const binding="project:1", calls=[]
 function put(mid,key,value){
  const dir=path.join(box,"live",mid)
  fs.mkdirSync(dir,{recursive:true})
  fs.writeFileSync(path.join(dir,key),JSON.stringify({binding,value}))
 }
 const transport={
  binding:()=>binding,receiver:async()=>({binding,idle:false}),
  async wake(){throw Error("busy")},
  async inspect(target,mid,turnId){
    return {target,idle:true,received:!!turnId,reply:turnId?{mid,turnId,value:"delivered"}:null}
  },
  async send(threadId,mid){calls.push(mid);return {threadId,turnId:"turn-"+mid}}
 }
 const start=ids=>require("./peer_host.js")({box,target:"original",ids,binding,transport,delay:5,wakeAfter:0})
 try{
   put("A","request","A");put("A","claim",true);put("A","reply","A")
   put("B","request","B")
   const a=start(["A"])(20)
   assert.equal(await start(["B"])(6),"awaiting-ack")
   assert.deepEqual(calls,["B"])
   put("A","ack",true)
   assert.equal(await a,"acknowledged")
 }finally{fs.rmSync(box,{recursive:true,force:true})}
})

test("Codex original sender: delayed notice wakes once and carries IDs only",async()=>{
 const sent=[]
 const tools={
  mcp__codex_app__read_thread:async({threadId})=>({content:[{text:JSON.stringify({thread:{id:threadId,status:{type:"idle"}},turns:[]})}]}),
  mcp__codex_app__send_message_to_thread:async req=>{
    sent.push(req)
    return {content:[{text:JSON.stringify({threadId:req.threadId,turnId:"receipt1"})}]}
  }
 }
 const {origin,destination}=require("./peer_codex.js")({tools,threadId:"original",binding:"b",
   currentBinding:()=>"b",approved:new Map([["A","private material"]])})
 assert.equal(destination.wake,undefined)
 await assert.rejects(origin.wake("b",["B"]))
 assert.equal((await origin.wake("b",["A"])).id,"receipt1")
 assert.equal(sent.length,1)
 assert.equal(sent[0].threadId,"original")
 assert.ok(!sent[0].prompt.includes("private material"))
})

test("idle lost before send and wake: retry only definite non-delivery",async()=>{
 const fs=require("node:fs"),path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"race-"))
 const dir=path.join(box,"live","A"), binding="b"
 let checks=0, sends=0, attempts=0
 const transport={
  binding:()=>binding,
  async inspect(target,mid,turnId){
   return {target,idle:++checks!==3,reply:turnId?{turnId,mid,value:"late"}:null}
  },
  async send(threadId){sends++;return {threadId,turnId:"1"}},
  async receiver(){return {idle:true,binding}},
  async wake(){
   if(++attempts===1)return {deferred:true}
   throw Error("ambiguous")
  }
 }
 const start=()=>require("./peer_host.js")({box,target:"t",ids:["A"],binding,transport,delay:2,wakeAfter:0})
 try{
  fs.mkdirSync(dir,{recursive:true})
  fs.writeFileSync(path.join(dir,"request"),JSON.stringify({binding,value:"q"}))
  assert.equal(await start()(12),"awaiting-ack")
  assert.equal(await start()(3),"awaiting-ack")
  assert.equal(sends,1)
  assert.equal(attempts,2)
 }finally{fs.rmSync(box,{recursive:true,force:true})}
})

test("transport timeout before and after dispatch recovers without replay",async()=>{
 const fs=require("node:fs"),path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"timeout-"))
 const dir=path.join(box,"live","A"),binding="b"
 let checks=0,sends=0
 const fail=()=>{throw Object.assign(Error("timeout"),{code:"ETIMEDOUT"})}
 const transport={
  binding:()=>binding,
  async inspect(target,mid){
   if(++checks===3)fail()
   return {target,idle:true,reply:sends?{turnId:"recovered",mid,value:"answer"}:null}
  },
  async send(){sends++;fail()}
 }
 try{
  fs.mkdirSync(dir,{recursive:true})
  fs.writeFileSync(path.join(dir,"request"),JSON.stringify({binding,value:"q"}))
  const run=require("./peer_host.js")({box,target:"t",ids:["A"],binding,transport,delay:1})
  assert.equal(await run(10),"drained")
  assert.equal(sends,1)
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir,"turn"))).value,"recovered")
 }finally{fs.rmSync(box,{recursive:true,force:true})}
})

function sandbox(t){
 const fs=require("node:fs"),path=require("node:path")
 const box=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"peer-"))
 t.after(()=>fs.rmSync(box,{recursive:true,force:true}))
 const binding="r",sent=[],alerts=[]
 const file=(mid,key)=>path.join(box,"live",mid,key)
 function put(mid,key,value){
   fs.mkdirSync(path.dirname(file(mid,key)),{recursive:true})
   fs.writeFileSync(file(mid,key),JSON.stringify({binding,value}))
 }
 const transport={
   binding:()=>binding,
   async inspect(target,mid,turnId){
     return {target,idle:true,reply:turnId?{mid,turnId,value:"answer"}:null}
   },
   async send(threadId,mid){sent.push(mid);return {threadId,turnId:mid+"-turn"}}
 }
 put("A","request","q")
 const run=(ids=["A"],opts={})=>require("./peer_host.js")({
   box,binding,target:"test",ids,transport,delay:1,rpcMs:50,wakeAfter:0,
   report:m=>alerts.push(m),...opts})
 return {box,file,put,run,sent,alerts,transport,fs}
}

test("claim survives pause before dispatch, restart sends once",async t=>{
 const {run,transport,sent,box,fs,file}=sandbox(t)
 const inspect=transport.inspect
 let n=0
 transport.inspect=async(...args)=>{
  if(++n===3)fs.writeFileSync(box+"/paused","")
  return inspect(...args)
 }
 assert.equal(await run()(1),"pending")
 assert.ok(fs.existsSync(file("A","claim")))
 assert.ok(!fs.existsSync(file("A","sending")))
 fs.unlinkSync(box+"/paused")
 assert.equal(await run()(3),"drained")
 assert.deepEqual(sent,["A"])
})

test("a hanging receiver cannot starve new approved work or a valid sibling",async t=>{
 const {run,put,sent,transport}=sandbox(t)
 put("A","reply","a")
 transport.receiver=()=>new Promise(()=>{})
 transport.wake=()=>assert.fail()
 let tick=0
 const ids=()=>++tick===1?["A","missing"]:["A","missing","B"]
 put("B","request","b")
 await run(ids,{rpcMs:8})(4)
 assert.deepEqual(sent,["B"])
})

test("wake failure before commit recovers, lost receipt is found by token",async t=>{
 const {run,put,transport,file,fs}=sandbox(t)
 put("A","reply","a")
 let n=0,sends=0,expected
 Object.assign(transport,{
   stagedWake:true,receiver:async()=>({idle:true,binding:"r"}),
   async wake(b,ids,commit,token){
     if(!n++)throw Error("preflight")
     assert.ok(commit())
     expected=token;sends++;throw Error("ambiguous")
   },
   async lookupWake(token){assert.equal(token,expected);return {id:"seen"}}
 })
 await run()(1)
 assert.ok(!fs.existsSync(file("A","wake")))
 await run()(1)
 await run()(2)
 assert.equal(sends,1)
 assert.equal(JSON.parse(fs.readFileSync(file("A","notification"))).value,"seen")
})

test("only a confirmed failed notification allows one replacement",async t=>{
 const {run,put,transport}=sandbox(t)
 put("A","reply","a")
 let n=0
 Object.assign(transport,{
   receiver:async()=>({idle:true,binding:"r"}),
   async wake(){return {binding:"r",id:String(++n)}},
   async lookupWake(token,id){return {id,failed:true}}
 })
 await run()(5)
 assert.equal(n,2)
})

test("Codex pages by turn, ignores quoted tags, recovers a final-only turn",async()=>{
 const tools={async mcp__codex_app__read_thread({cursor}){
   const turns=cursor?[{id:"old",status:"completed",items:[
    {type:"agentMessage",phase:"final_answer",text:"[peer:A] answer"}]}]:
    [{id:"other",status:"completed",items:[
     {type:"userMessage",content:[{text:"[peer:B] quote [peer:A] here"}]}]}]
   return {content:[{text:JSON.stringify({turns,page:cursor?{}:{nextCursor:"2"},
     thread:{id:"t",status:{type:"idle"}}})}]}
 }}
 const {destination:d}=require("./peer_codex.js")({tools,threadId:"t",binding:"r",
   currentBinding:()=>"r",approved:new Map([["A","q"]])})
 assert.equal((await d.inspect("t","A",null,null,false)).received,false)
 assert.equal((await d.inspect("t","A","old")).reply.value,"[peer:A] answer")
 assert.equal((await d.inspect("t","A",null)).reply.turnId,"old")
})

test("timed out preflight cannot later commit or block a retry",async t=>{
 const {run,transport,sent}=sandbox(t)
 const send=transport.send
 let stale
 transport.staged=true
 transport.send=async(target,mid,input,commit)=>{
   if(!stale){stale=commit;return new Promise(()=>{})}
   assert.ok(commit())
   return send(target,mid)
 }
 await run()(1)
 assert.equal(stale(),false)
 assert.equal(await run()(2),"drained")
 assert.deepEqual(sent,["A"])
})

test("worker exit holding lock after claim is supervised and reclaimed",async t=>{
 const {box,file,fs}=sandbox(t)
 const factory=box+"/factory.cjs"
 fs.writeFileSync(factory,`
 module.exports=()=>({
   box:__dirname,binding:"r",target:"test",ids:["A"],delay:1,
   transport:{
     binding:()=>"r",
     async inspect(target,mid,turnId){
       const fs=require("node:fs")
       if(fs.existsSync(__dirname+"/live/A/claim")&&!fs.existsSync(__dirname+"/once")){
         fs.writeFileSync(__dirname+"/once","1")
         process.exit(3)
       }
       return {target,idle:true,reply:turnId?{mid,turnId,value:"answer"}:null}
     },
     async send(threadId){return {threadId,turnId:"one"}}
   }})
 `)
 const events=[]
 await require("./peer_supervisor.js")(factory,{delay:5,signal:AbortSignal.timeout(5000),report:x=>events.push(x)})
 assert.deepEqual(events,["peer worker restarting"])
 assert.ok(fs.existsSync(file("A","reply")))
})

test("dynamic approval failures skip bad IDs and stop revoked work",async t=>{
 const {run,put,sent,transport,alerts}=sandbox(t)
 put("B","request","b")
 let unavailable=true,revoked=false
 const list=()=>{
   if(unavailable){unavailable=false;throw Error("offline")}
   return revoked?["../bad","B"]:["../bad","A","B"]
 }
 const inspect=transport.inspect
 transport.inspect=async(...a)=>{revoked=true;return inspect(...a)}
 await run(list)(5)
 assert.deepEqual(sent,["B"])
 assert.equal(alerts.filter(a=>a.startsWith("route ")).length,2)
})

test("completed without final is reconciled when final becomes visible",async t=>{
 const {run,sent,transport}=sandbox(t)
 const inspect=transport.inspect
 let missing=true
 transport.inspect=async(...a)=>{
   if(a[2] && missing){missing=false;throw Object.assign(Error(),{code:"VERIFY_REPLY"})}
   return inspect(...a)
 }
 assert.equal(await run()(4),"drained")
 assert.deepEqual(sent,["A"])
})

test("hung connection holding a live handle is terminated and reconnected",async t=>{
 const {box,fs}=sandbox(t)
 const factory=box+"/connect.cjs"
 fs.writeFileSync(factory,`
 module.exports=()=>{
   const fs=require("node:fs")
   if(fs.existsSync(__dirname+"/once"))return null
   fs.writeFileSync(__dirname+"/once","1")
   setInterval(()=>{},5000)
   return new Promise(()=>{})
 }`)
 const events=[]
 await require("./peer_supervisor.js")(factory,{delay:1,connectMs:900,
   signal:AbortSignal.timeout(5000),report:x=>events.push(x)})
 assert.deepEqual(events,["peer connection timeout","peer worker restarting"])
})
