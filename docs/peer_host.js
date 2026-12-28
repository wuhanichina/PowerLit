// Node adapter for peer_wait.py records. Transport is supplied by the active,
// authorized desktop host. Only explicitly approved message IDs are eligible.
const fs = require("node:fs")
const path = require("node:path")
const {randomUUID,createHash} = require("node:crypto")
const drain = require("./peer_queue.js")

function mailbox({box, target, binding, ids, transport, delay=250, wakeAfter=5000, rpcMs=30000, report=console.warn}) {
  if (!target || !binding || (typeof ids!=="function" && (!ids.length || ids.some(id=>!/^[a-zA-Z0-9_-]{1,80}$/.test(id)))))
    throw Error("invalid route")
  if (!!transport.wake !== !!transport.receiver) throw Error("incomplete wake transport")
  const root=fs.realpathSync(box)
  const checked = p => {
    if(fs.realpathSync(p)!==p) throw Error("redirected record")
    return p
  }
  const dir=mid=>checked(path.join(root,"live",mid))
  function read(mid,key) {
    const p=path.join(dir(mid),key)
    if(!fs.existsSync(p))return null
    const r=JSON.parse(fs.readFileSync(checked(p),"utf8"))
    if(r.binding!==binding) throw Error("binding changed")
    return r.value
  }
  function create(mid,key,value) {
    const p=path.join(dir(mid),key), tmp=p+"."+randomUUID()
    fs.writeFileSync(tmp,JSON.stringify({binding,value}),{flag:"wx",mode:0o600})
    try {fs.linkSync(tmp,p);return true}
    catch(e){if(e.code==="EEXIST") return false;throw e}
    finally{fs.unlinkSync(tmp)}
  }
  function verify(t,j) {
    if((typeof ids==="function" && !new Set(ids()).has(j.mid)) || target!==t || transport.binding()!==binding || fs.existsSync(path.join(root,"paused")) ||
       read(j.mid,"request")!==j.input) throw Error("changed route, input or pause")
  }
  // A loopback listener is an OS-owned mutex. No protocol or mailbox data is exposed.
  const port=20000+createHash("sha256").update(target).digest().readUInt16BE()%28000
  async function acquire(){
    const server=require("node:net").createServer(socket=>socket.destroy())
    return new Promise((resolve,reject)=>{
      server.once("error",e=>e.code==="EADDRINUSE"?resolve(null):reject(e))
      server.listen({host:"127.0.0.1",port,exclusive:true},()=>resolve(()=>server.close()))
    })
  }
  const sleep=()=>new Promise(resolve=>setTimeout(resolve,delay))
  async function rpc(fn){
    const controller=new AbortController()
    let timer
    try {
      return await Promise.race([fn(controller.signal),new Promise((_,reject)=>{
        timer=setTimeout(()=>{
          controller.abort()
          reject(Object.assign(Error("transport deadline"),{code:"ETIMEDOUT"}))
        },rpcMs)
      })])
    } finally {clearTimeout(timer);controller.abort()}
  }
  const warned=new Set()
  function warn(mid,phase){
    const id=mid+" "+phase
    if(!warned.has(id)){warned.add(id);report(id)}
  }
  function job(mid){
    const input=read(mid,"request")
    if(!input)throw Error("missing request")
    const claim=read(mid,"claim")
    return {mid,binding,input,turnId:read(mid,"turn"),
      reserved:!!read(mid,"sending") || (!!claim && claim!=="queued-v2")}
  }
  const host={
    async inspect(t,j){
      verify(t,j)
      const state=await rpc(signal=>transport.inspect(t,j.mid,read(j.mid,"turn"),signal,j.reserved))
      verify(t,j)
      if(state.missing)warn(j.mid,"recorded turn absent")
      if(j.reserved && !state.received && !state.reply)warn(j.mid,"unknown delivery; reconcile")
      return {...state,binding,received:state.received||!!read(j.mid,"turn")}
    },
    async reserve(t,j){
      verify(t,j)
      return create(j.mid,"claim","queued-v2") || read(j.mid,"claim")==="queued-v2"
    },
    async send(t,j){
      const s=await host.inspect(t,j)
      if(!s.idle||s.received||s.reply||s.target!==t||s.paused)return {deferred:true}
      const commit=()=>{
        verify(t,j)
        return !read(j.mid,"reply") && !read(j.mid,"turn") && create(j.mid,"sending",true)
      }
      if(!transport.staged && !commit())return {deferred:true}
      return rpc(signal=>transport.send(t,j.mid,j.input,()=>!signal.aborted && commit()))
    },
    async record(t,j,id){
      verify(t,j)
      if(!create(j.mid,"turn",id)&&read(j.mid,"turn")!==id)throw Error("turn mismatch")
      j.turnId=id
    },
    async deliver(t,j,r){
      verify(t,j)
      create(j.mid,"claim",true)
      await host.record(t,j,r.turnId)
      if(!create(j.mid,"reply",r.value)&&read(j.mid,"reply")!==r.value)throw Error("reply mismatch")
    },
    wait:async()=>{}
  }
  async function notify(j){
    const mid=j.mid
    if(!transport.wake || read(mid,"ack"))return
    if(Date.now()-fs.statSync(checked(path.join(dir(mid),"reply"))).mtimeMs<wakeAfter)return
    for(let n=0;n<2;n++){
      const key=n?"wake2":"wake", receipt=n?"notification2":"notification"
      const token=read(mid,key)
      if(token){
        if(!transport.lookupWake || typeof token!=="string"){warn(mid,"awaiting acknowledgment");return}
        const state=await rpc(signal=>transport.lookupWake(token,read(mid,receipt),signal))
        verify(target,j)
        if(state.id)create(mid,receipt,state.id)
        if(state.failed && state.id && n===0)continue
        if(!state.id || state.failed || state.completed)warn(mid,"check unacknowledged wake")
        return
      }
      const receiver=await rpc(signal=>transport.receiver(signal))
      if(!receiver.idle||receiver.paused||receiver.binding!==binding)return
      const id=randomUUID()
      const valid=()=>{verify(target,j);return !read(mid,"ack") && !read(mid,key)}
      const commit=()=>valid() && create(mid,key,id)
      if(!transport.stagedWake && !commit())return
      const result=await rpc(signal=>transport.wake(binding,[mid],()=>!signal.aborted && commit(),id))
      if(result?.deferred){
        if(!transport.stagedWake && read(mid,key)===id)fs.unlinkSync(checked(path.join(dir(mid),key)))
        return
      }
      if(result?.binding!==binding || !result.id)throw Error("unknown wake receipt")
      create(mid,receipt,result.id)
      return
    }
  }
  return async(budget=Infinity,signal)=>{
    if(!(delay>0&&budget>0&&rpcMs>0))throw Error("invalid timing")
    const dynamic=typeof ids==="function"
    const blocked=new Set()
    let status="pending",cursor=0,noticeCursor=0
    for(let tick=0;tick<budget && !signal?.aborted;tick++){
      const known=new Set()
      try{
        const list=dynamic?ids():ids
        if(typeof list==="string")throw Error("invalid list")
        for(const mid of list){
          if(typeof mid!=="string" || !/^[a-zA-Z0-9_-]{1,80}$/.test(mid)){
            warn("route","invalid ID")
            continue
          }
          known.add(mid)
        }
      }catch{
        warn("route","approval list unavailable")
        await sleep()
        continue
      }
      const release=await acquire()
      if(!release){if(tick===20)warn("route","busy lock");await sleep();continue}
      try{
        if(fs.existsSync(path.join(root,"paused"))||transport.binding()!==binding)
          throw Error("binding changed or paused")
        const jobs=[],notices=[]
        let broken=false
        for(const mid of known){
          try{
            if(read(mid,"ack"))continue
            if(blocked.has(mid) && !read(mid,"reply")){broken=true;continue}
            const j=job(mid)
            if(!read(mid,"reply"))jobs.push(j)
            else if(transport.wake)notices.push(j)
          }catch{broken=true;warn(mid,"invalid record")}
        }
        if(jobs.length){
          const j=jobs[cursor++%jobs.length]
          try{await drain({...host,pending:async()=>[j]},target,1)}
          catch(e){
            if(e.code==="FAILED_TURN")blocked.add(j.mid)
            warn(j.mid,"dispatch "+(e.code||"check transport"))
          }
        }
        if(notices.length){
          const j=notices[noticeCursor++%notices.length]
          try{await notify(j)}
          catch(e){
            warn(j.mid,"wake "+(e.code||"check transport"))
          }
        }
        status=broken||jobs.some(j=>!read(j.mid,"reply"))?"pending":
          !transport.wake?"drained":[...known].every(mid=>read(mid,"ack"))?"acknowledged":"awaiting-ack"
        if(!dynamic && (status==="drained"||status==="acknowledged"))return status
      }finally{release()}
      await sleep()
    }
    return status
  }
}
module.exports=mailbox
