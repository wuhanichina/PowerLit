// Run a trusted, host-supplied route factory in a replaceable worker.
// Credentials, approval and the live desktop connection stay in the host.
const {Worker,isMainThread,workerData,parentPort}=require("node:worker_threads")
const path=require("node:path")

async function supervise(factory,{signal,delay=1000,connectMs=30000,report=console.warn}={}){
  if(!path.isAbsolute(factory))throw Error("absolute host module required")
  let failures=0
  while(!signal?.aborted){
    const worker=new Worker(__filename,{workerData:{factory,peerWorker:true}})
    const stop=()=>worker.terminate()
    signal?.addEventListener("abort",stop,{once:true})
    const deadline=setTimeout(()=>{
      report("peer connection timeout")
      stop()
    },connectMs)
    let stopped=false
    worker.on("message",m=>{if(m==="connected")clearTimeout(deadline);if(m==="done")stopped=true})
    worker.on("error",()=>report("peer worker failed"))
    await new Promise(resolve=>worker.once("exit",resolve))
    clearTimeout(deadline)
    signal?.removeEventListener("abort",stop)
    if(stopped || signal?.aborted)return
    report("peer worker restarting")
    await new Promise(resolve=>setTimeout(resolve,Math.min(30000,delay*2**Math.min(5,failures++))))
  }
}

if(!isMainThread && workerData?.peerWorker){
  (async()=>{
    const route=await require(workerData.factory)()
    parentPort.postMessage("connected")
    if(route){
      const run=require("./peer_host.js")(route)
      await run()
    }
    parentPort.postMessage("done")
    parentPort.close()
  })().catch(()=>process.exit(1))
}
module.exports=supervise
