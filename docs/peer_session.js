// The desktop host supplies an authorized role, exact route and approved input.
// Resolve the mailbox with this project's rules, including linked worktrees.
const fs=require("node:fs")
const path=require("node:path")
const {execFileSync}=require("node:child_process")
const root=path.resolve(__dirname,"..")
function mailbox(){
  const code='import sys,json;sys.path.insert(0,"docs");import discuss;print(json.dumps(str(discuss.location())))'
  return JSON.parse(execFileSync("python",["-X","utf8","-B","-c",code],
    {cwd:root,encoding:"utf8",windowsHide:true}))
}
function state(box){
  if(!fs.existsSync(box))return "unconfigured"
  if(fs.realpathSync(box)!==box)throw Error("redirected mailbox")
  const has=name=>fs.existsSync(path.join(box,name))
  if(has("paused")||has("session-paused"))return "paused"
  if(!has("provider.py")||!has("peer-settings.json"))return "unconfigured"
  const settings=JSON.parse(fs.readFileSync(path.join(box,"peer-settings.json"),"utf8").replace(/^\uFEFF/,""))
  return ["codex","claude"].every(p=>settings.peers?.includes(p))?"enabled":"unconfigured"
}
function route({box,target,binding,currentBinding,approved,tools,role,scope,origin}){
  const local=mailbox()
  if(box!==local||state(local)!=="enabled"||role!=="00"||scope!=="engineering"||
    !target||!binding||!(approved instanceof Map)||!tools||currentBinding()!==binding)return null
  const check=()=>state(local)==="enabled"?currentBinding():null
  const endpoint=require("./peer_codex.js")({tools,threadId:target,binding,currentBinding:check,approved})
  return {box:local,target,binding,ids:()=>Array.from(approved.keys()),
    transport:{...origin,...endpoint.destination}}
}
module.exports={mailbox,state,route}
if(require.main===module){
  if(process.argv.length!==3||process.argv[2]!=="--status")throw Error("expected --status")
  const box=mailbox()
  console.log(JSON.stringify({mode:state(box),host:"requires active desktop route"}))
}
