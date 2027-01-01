import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

import resident as r


class Resident(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        env=patch.object(os, "environ", dict(os.environ, HOME=temp.name, USERPROFILE=temp.name,
                         LOCALAPPDATA=temp.name, CI="", GITHUB_ACTIONS="", STUDIO_DISCUSSION_ACTIVE=""))
        env.start()
        self.addCleanup(env.stop)
        self.db=r.db_open(self.root/"state")
        self.addCleanup(self.db.close)

    def make(self,n):
        root=self.root/str(n)
        (root/"docs").mkdir(parents=True)
        (root/"docs/discuss.py").touch()
        box=root/".local/peers"
        box.mkdir(parents=True)
        (box/"provider.py").write_text("# offline adapter", "utf8")
        (box/"peer-settings.json").write_text('{"peers":["codex","claude"]}')
        r.register(self.db,root,box)
        for c in r.CLIENTS:r.bind(self.db,str(box),c,str(uuid.uuid4()))
        return r.project(self.db,root)

    def test_ineligible_project_never_registers_or_starts_host(self):
        import sys
        root=self.root/"unbound"
        (root/"docs").mkdir(parents=True)
        (root/"docs/discuss.py").touch()
        box=root/".local/peers"
        box.mkdir(parents=True)
        provider=box/"provider.py"
        provider.write_text("# offline adapter", "utf8")
        settings=box/"peer-settings.json"

        def rejected():
            self.assertFalse(r.enabled(box))
            with self.assertRaises(ValueError):
                r.register(self.db,root,box)
            if os.name=="nt":
                with patch.object(sys,"argv",["resident.py","register",str(root),str(box)]), \
                     patch.object(sys,"stdout"), patch.object(r,"db_open",return_value=self.db), \
                     patch.object(r,"ensure_host",side_effect=AssertionError("host started")), \
                     self.assertRaises(ValueError):
                    r.main()
            self.assertEqual(self.db.execute("SELECT count(*) FROM projects").fetchone()[0],0)

        rejected()
        for raw in ('{', '{"peers":["codex"]}', '{"peers":{"codex":1,"claude":1}}',
                    '{"peers":["codex","claude","unknown"]}', '{"peers":["codex","claude","codex"]}'):
            settings.write_text(raw,"utf8")
            rejected()
        settings.write_text('{"peers":["codex","claude"]}',"utf8")
        for name in ("paused","session-paused"):
            (box/name).touch()
            rejected()
            (box/name).unlink()
        provider.write_bytes(b"")
        rejected()

    def test_ten(self):
        ps=[self.make(i) for i in range(10)]
        for i,p in enumerate(ps):
            r.post(self.db,p,"claude",str(i),"question "+str(i))
        self.assertEqual(len(list(r.jobs(self.db,"codex"))),10)
        for i,p in enumerate(ps):
            mid=str(i)
            with self.assertRaises(ValueError):
                r.reserve(self.db,"codex",mid,ps[i-1]["codex"])
            r.reserve(self.db,"codex",mid,p["codex"])
            with self.assertRaises(ValueError):
                r.reserve(self.db,"codex",mid,p["codex"])
            r.receipt(self.db,mid,p["codex"],str(uuid.uuid4()))
            self.assertEqual(r.interact(self.db,p,"codex",mid,"read"),"question "+mid)
            r.interact(self.db,p,"codex",mid,"answer","answer "+mid)
            r.reserve(self.db,"claude",mid,p["claude"])
            self.assertEqual(r.interact(self.db,p,"claude",mid,"read"),"answer "+mid)
            r.interact(self.db,p,"claude",mid,"ack")
        for c in r.CLIENTS:self.assertFalse(list(r.jobs(self.db,c)))

    def test_same_number_across_projects(self):
        projects=[self.make(i) for i in range(10)]
        for sender,receiver in (("claude","codex"),("codex","claude")):
            mid="shared-"+sender
            for i,p in enumerate(projects):
                r.post(self.db,p,sender,mid,"q"+str(i))
                with self.assertRaises(sqlite3.IntegrityError):
                    r.post(self.db,p,sender,mid,"duplicate")
                r.reserve(self.db,receiver,mid,p[receiver])
            turns={}
            for i,p in reversed(list(enumerate(projects))):
                turn=str(uuid.uuid4())
                turns[p["box"]]=turn
                if receiver=="codex":
                    r.receipt(self.db,mid,p["codex"],turn)
                self.assertEqual(r.interact(self.db,p,receiver,mid,"read"),"q"+str(i))
                r.interact(self.db,p,receiver,mid,"answer","a"+str(i))
                r.reserve(self.db,sender,mid,p[sender])
                if sender=="codex":
                    r.receipt(self.db,mid,p["codex"],turn)
                self.assertEqual(r.interact(self.db,p,sender,mid,"read"),"a"+str(i))
                r.interact(self.db,p,sender,mid,"ack")
            field="turn" if receiver=="codex" else "replyturn"
            self.assertEqual(dict(self.db.execute("select box,"+field+" from messages where mid=?",(mid,))),turns)

    def test_legacy_copy_preserves_inflight(self):
        a,b=self.make(1),self.make(2)
        self.db.executescript("""drop table messages;
            create table messages(mid TEXT PRIMARY KEY,box TEXT,generation TEXT,
            sender TEXT,phase TEXT,created REAL,turn TEXT,replyturn TEXT);""")
        r.post(self.db,a,"claude","same","first")
        r.reserve(self.db,"codex","same",a["codex"])
        turn=str(uuid.uuid4())
        r.receipt(self.db,"same",a["codex"],turn)
        source=self.root/"state/queue.sqlite"
        original=source.read_bytes()
        dest=self.root/"copy"
        r.upgrade_copy(source,dest)
        with self.assertRaises(FileExistsError):
            r.upgrade_copy(source,dest)
        copy=r.db_open(dest)
        self.addCleanup(copy.close)
        r.post(copy,b,"claude","same","second")
        rows={j["box"]:j for j in r.jobs(copy,"codex")}
        self.assertEqual(rows[a["box"]]["turn"],turn)
        self.assertEqual(rows[b["box"]]["phase"],"queued")
        with self.assertRaises(ValueError):
            r.reserve(copy,"codex","same",a["codex"])
        self.assertEqual(source.read_bytes(),original)

    def test_restart_pause(self):
        p=self.make(1)
        r.post(self.db,p,"codex","M","question")
        with r.db_open(self.root/"state") as db:
            for name in ("paused","session-paused"):
                pause=Path(p["box"])/name
                pause.touch()
                self.assertFalse(list(r.jobs(db,"claude")))
                pause.unlink()
            r.reserve(db,"claude","M",p["claude"])
            r.interact(db,p,"claude","M","read")
            r.payload(p,"M","reply","recovered")
            r.reconcile(db)
            self.assertEqual(r.interact(db,p,"codex","M","read"),"recovered")
            r.interact(db,p,"codex","M","ack")
        db.close()

    def test_handoff(self):
        p=self.make(1)
        box=p["box"]
        new=str(uuid.uuid4())
        old=p["codex"]
        for approved,previous in [(False,old),(True,new)]:
            with self.assertRaises(ValueError):
                r.rebind(self.db,box,"codex",previous,new,approved=approved)
        r.post(self.db,p,"codex","one","q")
        for phase in ("queued","sent","read","reply","notified","read-reply"):
            with self.db:
                self.db.execute("update messages set phase=?",(phase,))
            with self.assertRaisesRegex(ValueError,"outstanding"):
                r.rebind(self.db,box,"codex",old,new,approved=True)
        r.interact(self.db,p,"codex","one","ack")
        r.rebind(self.db,box,"codex",old,new,approved=True)
        fresh=r.project(self.db,self.root/"1")
        self.assertEqual(fresh["codex"],new)
        self.assertEqual(fresh["claude"],p["claude"])
        self.assertNotEqual(fresh["generation"],p["generation"])
        with self.assertRaisesRegex(ValueError,"Stale"):
            r.post(self.db,p,"codex","two","q")
        r.post(self.db,fresh,"codex","two","q")
        self.assertEqual(r.payload(p,"one","request"),"q")

    def test_missing_dispatcher_and_listener(self):
        p=self.make(1)
        with patch.object(r,"STATE",self.root/"state"):
            status=r.diagnostics(self.db,p)
        self.assertTrue(status["paired"])
        for key in ("dispatcher_configured","recent_check","host","claude_idle_listener"):
            self.assertFalse(status[key])

    def test_closed_is_not_ack(self):
        p=self.make(1)
        r.post(self.db,p,"claude","id","question")
        r.reserve(self.db,"codex","id",p["codex"])
        row,=r.outstanding(self.db,p)
        for phase,approved in [("sent",False),("queued",True)]:
            with self.assertRaises(ValueError):
                r.close_unresolved(self.db,p,"id",phase,row["generation"],"lost",approved=approved)
        r.close_unresolved(self.db,p,"id","sent",row["generation"],"lost",approved=True)
        self.assertFalse(r.outstanding(self.db,p))
        self.assertFalse(list(r.jobs(self.db,"codex")))
        self.assertEqual(self.db.execute("select previous from closures").fetchone()[0],"sent")
        self.assertFalse((Path(p["box"])/"live/id/ack").exists())
        r.rebind(self.db,p["box"],"codex",p["codex"],str(uuid.uuid4()),approved=True)

    def test_late_receipt(self):
        p=self.make(1)
        for sender,other in (("codex","claude"),("claude","codex")):
            mid=sender
            r.post(self.db,p,sender,mid,"question")
            r.reserve(self.db,other,mid,p[other])
            r.interact(self.db,p,other,mid,"read")
            r.interact(self.db,p,other,mid,"answer","a")
            r.reserve(self.db,sender,mid,p[sender])
            r.interact(self.db,p,sender,mid,"read")
            r.interact(self.db,p,sender,mid,"ack")
            r.receipt(self.db,mid,p["codex"],str(uuid.uuid4()))
            with self.assertRaises(ValueError):
                r.receipt(self.db,mid,p["codex"],str(uuid.uuid4()))
            self.assertFalse(r.outstanding(self.db,p))

    def test_binding(self):
        p=self.make(2)
        with self.assertRaises(ValueError):r.bind(self.db,p["box"],"codex",str(uuid.uuid4()))
        with self.assertRaises(ValueError):r.post(self.db,p,"codex","../other","q")
        with self.assertRaises(ValueError):r.post(self.db,p,"codex","m","password=never-send-test")
        self.assertFalse(list(r.jobs(self.db,"claude")))

    def test_cloud_and_invited_sessions_stop_before_opening_state(self):
        import sys
        p=self.make("local")
        for flag in ("CI","GITHUB_ACTIONS","STUDIO_DISCUSSION_ACTIVE"):
            with self.subTest(flag=flag), patch.dict(os.environ,{flag:"1"}):
                self.assertFalse(r.enabled(p["box"]))
                with self.assertRaises(ValueError):
                    r.register(self.db,self.root/"local",p["box"])
                with self.assertRaises(ValueError):
                    r.post(self.db,p,"codex","id","question")
                for op in ("register","join","post","rebind","serve","listen","pending","answer","ack"):
                    with patch.object(sys,"argv",["resident.py",op]), patch.object(sys,"stdout"), \
                         patch.object(r,"db_open",side_effect=AssertionError("opened state")), \
                         self.assertRaises(SystemExit):
                        r.main()

    def test_non_windows_hook_stops_before_opening_state(self):
        import sys
        from types import SimpleNamespace
        platform=os if os.name!="nt" else SimpleNamespace(name="posix")
        with patch.object(r,"os",platform),patch.object(sys,"argv",["resident.py","hook"]), \
             patch.object(r,"db_open",side_effect=AssertionError("opened state")), \
             patch.object(sys,"stdout") as stream:
            with self.assertRaisesRegex(SystemExit,"requires Windows"):
                r.main()

    def test_local_binding_scope(self):
        import sys
        a,b=self.make("one"),self.make("two")
        for action in ("local","status"):
            with patch.object(r,"db_open",return_value=self.db),patch.object(r,"STATE",self.root/"state"), \
                 patch.object(Path,"cwd",return_value=self.root/"one"),patch.object(sys,"stdout") as stream, \
                 patch.object(sys,"argv",["resident.py",action]):
                r.main()
                result="".join(c.args[0] for c in stream.write.call_args_list)
            for client in r.CLIENTS:
                self.assertNotIn(b[client],result)
                if action=="local":
                    self.assertEqual(json.loads(result)["bound"][client],a[client])
                else:
                    self.assertNotIn(a[client],result)

    def test_hook_utf8_on_gbk_pipe(self):
        import subprocess
        import sys
        p=self.make("中文项目")
        event={"cwd":str(self.root/"中文项目"),"session_id":p["claude"],
               "last_assistant_message":"接续验证，已完成。"}
        code="""
import sys
sys.path.insert(0,sys.argv[1])
import resident as r
sys.stdin.reconfigure(encoding="gbk")
db=r.db_open(r.Path(sys.argv[2]))
r.db_open=lambda:db
r.watcher=lambda conn,p,sid,hook: print("matched" if hook and p["claude"]==sid else "wrong")
sys.argv=["resident.py","hook"]
if sys.platform=="win32":
    r.main()
else:
    r.receive_hook(db)
"""
        result=subprocess.run([sys.executable,"-I","-B","-X","utf8=0","-c",code,
                               str(Path(r.__file__).parent),str(self.root/"state")],
                              input=json.dumps(event,ensure_ascii=False).encode("utf8"),env=dict(os.environ),
                              capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout.strip(),b"matched")

    def test_missing_request_does_not_block_next(self):
        p=self.make(4)
        for mid in ("missing","ready"):
            r.post(self.db,p,"codex",mid,"question")
        (Path(p["box"])/"live/missing/request").unlink()
        with patch.object(r,"any_live",return_value=True),patch("sys.stderr",new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit):
                r.wait_loop(self.db,p,p["claude"],True)
            self.assertIn("read ready",err.getvalue())
        self.assertEqual({x["mid"]:x["phase"] for x in r.outstanding(self.db,p)},
                         {"missing":"queued","ready":"sent"})

    def test_rewake(self):
        p=self.make(3)
        r.post(self.db,p,"codex","X","question")
        with patch.object(r,"any_live",return_value=True),patch("sys.stderr",new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as e:r.wait_loop(self.db,p,p["claude"],True)
            self.assertEqual(e.exception.code,2)
            self.assertIn("read X",err.getvalue())
            self.assertNotIn("question",err.getvalue())



class NewProject(unittest.TestCase):
    @unittest.skipUnless(os.name=="nt","Windows desktop relay")
    def test_registration_from_template(self):
        import subprocess
        import sys
        import shutil
        with tempfile.TemporaryDirectory() as t:
            home=Path(t).resolve()
            root=home/"project"
            docs=root/"docs"
            docs.mkdir(parents=True)
            shared=home/".local/share/SoftwareTemplateLite/peers/v1"
            shared.mkdir(parents=True)
            for name in ["discuss.py","peer_start.py","bind_peers.py","resident.py"]:
                shutil.copyfile(Path(__file__).with_name(name),docs/name)
            shutil.copyfile(docs/"resident.py",shared/"resident.py")
            (shared/"provider.py").write_text('raise AssertionError("no external call")')
            (root/".gitignore").write_text("/.local/peers/\n")
            env=dict(os.environ,HOME=str(home),USERPROFILE=str(home),LOCALAPPDATA=str(home),
                     CODEX_THREAD_ID=str(uuid.uuid4()),GIT_CONFIG_COUNT="0")
            for flag in ("CI","GITHUB_ACTIONS","STUDIO_DISCUSSION_ACTIVE"):
                env.pop(flag,None)
            subprocess.run(["git","init","-q","-b","main"],cwd=root,check=True,env=env)
            cmd=[sys.executable,"-B","docs/discuss.py","codex","--role","00","--status"]
            out=subprocess.run(cmd,cwd=root,env=env,capture_output=True,check=True)
            self.assertEqual(out.stdout.strip(),b"configured")
            db=r.db_open(home/"SoftwareTemplateLite/relay")
            try:
                self.assertEqual(r.project(db,root)["codex"],env["CODEX_THREAD_ID"])
            finally:
                db.close()

if __name__=="__main__":unittest.main()
