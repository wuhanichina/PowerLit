"""Local routing and failure checks. Never starts any model."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import discuss as d
import bind_peers as binder


def environment(**changes):
    # Restoring an empty environment variable in Windows can remove Git config values.
    return patch.object(os, "environ", dict(os.environ, **changes))


class Discussion(unittest.TestCase):
    def test_senders_and_invitations(self):
        for role, default in (("codex","claude"), ("claude","codex"), ("antigravity","codex")):
            self.assertEqual(d.targets(role,"你们讨论一下"), (default,))
            others = set(d.PEERS) - {role}
            self.assertEqual(set(d.targets(role, "你们三方检查一下")), others)
            self.assertEqual(set(d.targets(role,"三方讨论")),others)
            for peer in others:
                self.assertEqual(d.targets(role, "请 " + peer + " 复核"), (peer,))
            for msg in ("你们讨论一下是什么意思","请不要三方讨论","如果问问 Claude","Codex 的用量",
                        "Gemini 4","查看旧意见","普通问题","不必找 Antigravity","“你们讨论一下”"):
                self.assertEqual(d.targets(role,msg), ())
        self.assertEqual(d.targets("codex", "找claude审查一下"), ("claude",))
        self.assertEqual(d.targets("codex", "让 Gemini 4 也来看看"), ("antigravity",))
        self.assertEqual(d.targets("claude", "请 Antigravity 参与讨论"), ("antigravity",))
        with environment(STUDIO_DISCUSSION_ACTIVE="1"):
            with self.assertRaises(ValueError):
                d.confirm("codex","三方讨论","loop")
        with self.assertRaises(ValueError):
            d.confirm("claude","三方讨论", "api_key=example")

    def test_role_and_selection(self):
        for sender in d.PEERS:
            choices = [peer for peer in d.PEERS if peer != sender]
            for invite in (choices[0], ",".join(choices)):
                self.assertEqual(d.confirm(sender, "", "C:/project https://example.org",
                                           role="00", invite=invite), tuple(invite.split(",")))
                for role in (None, "01", "02", "experience"):
                    with self.assertRaises(ValueError):
                        d.confirm(sender, "", "design", role=role, invite=invite)
        for invite in ("codex", "claude,claude", "unknown", ""):
            with self.assertRaises(ValueError):
                d.confirm("codex", "", "x", role="00", invite=invite)
        with self.assertRaises(ValueError):
            d.confirm("codex", "三方讨论", "x", role="02")
        with environment(STUDIO_DISCUSSION_ACTIVE="1"):
            with self.assertRaises(ValueError):
                d.confirm("codex", "", "x", role="00", invite="claude")

    def test_new_project_detects_shared_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            box = home / "project/.local/peers"
            with environment(HOME=str(home), USERPROFILE=str(home)):
                shared = d.shared_provider()
                self.assertTrue(shared.is_relative_to(home))
                self.assertFalse(d.configured(d.prepare(box, "00")))
                self.assertFalse(box.exists())
                shared.parent.mkdir(parents=True)
                shared.write_text("raise AssertionError('must not execute')", "utf8")
                for role in ("01", "02", "experience"):
                    d.prepare(box, role)
                    self.assertFalse(box.exists())
                with environment(STUDIO_DISCUSSION_ACTIVE="1"):
                    d.prepare(box, "00")
                    self.assertFalse(box.exists())
                self.assertTrue(d.configured(d.prepare(box, "00"), d.PEERS))
                self.assertEqual(d.project_peers(box), list(d.PEERS))
                self.assertEqual(json.loads((box / "peer-settings.json").read_text("utf8"))["gemini_model"], "latest-high")
                self.assertFalse((box / "rounds").exists())
                custom = home / "custom/.local/peers"
                custom.mkdir(parents=True)
                config = custom / "peer-settings.json"
                config.write_text('{"peers":["claude"]}', "utf8")
                (custom / "paused").touch()
                self.assertTrue(d.configured(d.prepare(custom, "00"), ["claude"]))
                self.assertFalse(d.configured(d.prepare(custom, "00"), ["codex"]))
                self.assertTrue((custom / "paused").exists())
                self.assertEqual(config.read_text("utf8"), '{"peers":["claude"]}')
                bad = home / "bad/.local/peers"
                bad.mkdir(parents=True)
                (bad / "peer-settings.json").write_text("{}", "utf8")
                self.assertFalse(d.configured(d.prepare(bad, "00")))
                self.assertEqual((bad / "peer-settings.json").read_text("utf8"), "{}")

    def test_shared_binding_and_project_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            env = {'USERPROFILE': str(home), 'HOME': str(home)}
            with environment(**env):
                shared = d.shared_provider()
                self.assertTrue(shared.is_relative_to(home))
                shared.parent.mkdir(parents=True)
                shared.write_text(
                    "import json,sys,pathlib,transport\n"
                    "config=json.loads(pathlib.Path('peer-settings.json').read_text('utf8'))['gemini_model']\n"
                    "print(json.dumps(dict(peer=sys.argv[1],answer=config+sys.stdin.read())))\n",
                    encoding='utf8')
                (shared.parent/'transport.py').write_text("# shared module", 'utf8')
                boxes = [home / n / '.local/peers' for n in ('甲','乙')]
                for box, tag in zip(boxes, ('left','right')):
                    box.mkdir(parents=True)
                    (box/'peer-settings.json').write_text(json.dumps(dict(peers=['claude'],gemini_model=tag)), 'utf8')
                    self.assertEqual(binder.bind(box), 'shared')
                    self.assertFalse(d.configured(box/'provider.py',['codex']))
                    self.assertEqual(binder.bind(box), 'already shared')
                    (box/'transport.py').write_text("raise AssertionError()", 'utf8')
                def send(i):
                    return d.exchange(boxes[i], 'codex', ('claude',), 'q', 'abc', 'same', topic='same')
                with ThreadPoolExecutor(2) as pool:
                    left, right = pool.map(send, [0,1])
                for i, (result, tag) in enumerate(((left,'left'), (right,'right'))):
                    self.assertTrue(result[1])
                    self.assertTrue(result[0].endswith(tag+'same'))
                    self.assertEqual(result, d.read(boxes[i], result[0].splitlines()[0]))
                (boxes[0]/'paused').touch()
                with self.assertRaises(ValueError):
                    send(0)
                self.assertEqual(send(1),right)
                self.assertEqual(set(shared.parent.iterdir()),{shared,shared.parent/"transport.py"})
                shared.unlink()
                self.assertFalse(d.configured(boxes[0]/'provider.py'))
                with self.assertRaises(ValueError):
                    binder.bind(boxes[0])

    def test_existing_adapter_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            box = root/'box'
            box.mkdir()
            target = box/'provider.py'
            target.write_bytes(b'custom')
            with patch.object(binder,'shared_provider',return_value=Path(__file__).resolve()):
                with self.assertRaises(ValueError):
                    binder.bind(box)
                self.assertEqual(target.read_bytes(),b'custom')
                with self.assertRaises(ValueError):
                    binder.bind(box, replace=True)
                (box/'peer-settings.json').write_text('{"peers":["claude"]}', 'utf8')
                binder.bind(box, replace=True)
                self.assertEqual(next(box.glob('previous-*/provider.py')).read_bytes(),b'custom')
                self.assertEqual(target.read_text('utf8'),binder.LAUNCHER)

    def test_shared_config_and_git_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Path(tmp)
            for value in ({}, [], {"peers":["unknown"]}, {"peers":["claude","claude"]},
                          {"peers":["antigravity"]}, {"peers":["antigravity"],"gemini_model":3}):
                (box/"peer-settings.json").write_text(json.dumps(value), encoding="utf8")
                with self.assertRaises(ValueError):
                    d.project_peers(box)
            with environment(GIT_DIR=tmp):
                with self.assertRaises(ValueError):
                    d.location()

    def test_post_check_warning_keeps_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Path(tmp).resolve()
            result, ok = d.exchange(box,"codex",("claude",),"q","base","p",
                                    run=lambda *args: {"answer":"complete","warning":True})
            self.assertTrue(ok)
            self.assertTrue(result.endswith("complete"))
            self.assertIn("核对本机订阅", result)
            self.assertEqual(d.read(box,result.splitlines()[0]), (result,ok))

    def test_empty_content(self):
        with self.assertRaises(ValueError):
            d.confirm("codex", "问问Claude", "  ")
        with patch.object(d.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout='{"peer":"claude","answer":"  "}')):
            with self.assertRaises(ValueError):
                d.call(Path("provider.py"), "claude", "test")

    def test_round_and_peer_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                d.reserve(Path(tmp), "design", 3, "a"*24)
        with patch.object(d, "PEERS", (*d.PEERS, "other")):
            with self.assertRaises(ValueError):
                d.confirm("codex", "", "design", role="00", invite="claude,antigravity,other")

    def test_two_worktrees_and_mock_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            main, other = Path(tmp)/'工作区', Path(tmp)/'second'
            def git(*args):
                return sp(['git','-c','user.name=Example','-c','user.email=example@example.invalid',
                           '-c','commit.gpgsign=false',*args], cwd=main)
            def sp(argv, cwd, data=None):
                return subprocess.run(argv, cwd=cwd, input=data, encoding='utf8', capture_output=True, check=True,
                                      env={k:v for k,v in os.environ.items() if k!='STUDIO_DISCUSSION_ACTIVE'}).stdout
            main.mkdir()
            git('init','-q','-b','main')
            (main/'.gitignore').write_text('/.local/peers/\n',encoding='utf8')
            git('add','.gitignore')
            git('commit','-qm','sample')
            git('worktree','add','-q','-b','review',str(other))
            box=main/'.local/peers'
            box.mkdir(parents=True)
            (box/'provider.py').write_text(
                "import json,sys,os\n"
                "assert os.environ['STUDIO_DISCUSSION_ACTIVE']=='1'\n"
                "prompt=sys.stdin.buffer.read().decode('utf8').replace('\\r\\n','\\n')\n"
                "assert prompt\n"
                "if prompt.endswith('END'):\n"
                "    print(json.dumps(dict(peer=sys.argv[1], answer='回复:'+prompt.split('BEGIN',1)[1])))\n"
                "    sys.exit()\n"
                "print(json.dumps(dict(peer=sys.argv[1], answer='offline-'+sys.argv[1])))\n",encoding='utf8')
            cmd=[sys.executable,'-B',str(Path(d.__file__).resolve())]
            for sender in d.PEERS:
                for receiver in d.PEERS:
                    if sender==receiver:
                        continue
                    argv=[*cmd,sender,'--trigger','请'+receiver+'复核','用例']
                    self.assertNotIn('offline-',sp(argv,other))
                    out=sp([*argv,'--send'],other)
                    self.assertIn('offline-'+receiver,out)
                    self.assertEqual(out,sp([*cmd,sender,'--show',out.splitlines()[0]],main))
            host = [*cmd, "codex", "--role", "00"]
            text = "中文代码 print(42) 🧪\n"*5000 + "END"
            long_cmd = [*host, "--invite", "claude", "--topic", "长文", "--send"]
            result = sp(long_cmd, other, "BEGIN"+text)
            self.assertTrue(result.rstrip().endswith("回复:"+text))
            self.assertEqual(result, sp([*host,"--show",result.splitlines()[0]],main))
            auto = [*host, "--invite", "claude,antigravity", "--topic", "暂停恢复", "--send"]
            def rejected(*args):
                with self.assertRaises(subprocess.CalledProcessError):
                    sp([*auto,*args],other)
            rejected("--follow-up","提前追问")
            sp([*host,"--pause"],main)
            self.assertEqual(sp([*host,"--status"],other).strip(),"paused")
            rejected("首问")
            self.assertIn("offline-claude",sp([*host,"--trigger","问问Claude","手动","--send"],other))
            sp([*host,"--resume"],other)
            self.assertEqual(sp([*host,"--status"],main).strip(),"configured")
            first=sp([*auto,"首问"],main)
            self.assertIn("offline-antigravity",first)
            self.assertEqual(first,sp([*auto,"首问"],other))
            rejected("替换首问")
            rejected("--follow-up","首问")
            takeover=[*cmd,"claude","--role","00","--invite","codex","--topic","暂停恢复","--send"]
            with self.assertRaises(subprocess.CalledProcessError) as duplicate:
                sp([*takeover,"首问"],other)
            self.assertIn("Round already used",duplicate.exception.stderr)
            self.assertIn("offline-codex",sp([*takeover,"--follow-up","反例"],other))
            rejected("--follow-up","第三轮")
            (box/"provider.py").unlink()
            self.assertEqual(sp([*host,"--status"],main).strip(),"unconfigured")
            with self.assertRaises(subprocess.CalledProcessError):
                sp([*host,"--invite","claude","--topic","新议题","--send","问题"],main)
            self.assertEqual(git('status','--porcelain'),'')

    def test_two_independent_answers_and_no_replay(self):
        calls=[]
        def model(path, name, prompt):
            calls.append((name,prompt))
            return {"answer":"test " + name + "\r\nnext", "model":"offline"}
        with tempfile.TemporaryDirectory() as wd:
            box=Path(wd).resolve()
            args=(box,"claude",d.targets("claude","三方讨论"),"问题","abc","identical input")
            body,ok=d.exchange(*args,run=model)
            self.assertTrue(ok)
            self.assertEqual(calls,[('codex','identical input'),('antigravity','identical input')])
            self.assertIn('test codex',body)
            self.assertIn('test antigravity',body)
            self.assertEqual((body,ok),d.exchange(*args,run=model))
            self.assertEqual(2,len(calls))
            with self.assertRaises(ValueError):
                d.read(box,"../other")

    def test_partial_reply(self):
        called=[]
        def model(path,name,prompt):
            called.append(name)
            if name=="claude":
                raise RuntimeError("simulate unavailable")
            return {"answer":"ok"}
        with tempfile.TemporaryDirectory() as wd:
            args=(Path(wd).resolve(),"codex",d.targets("codex","三方讨论"),"题目","s","p")
            r=d.exchange(*args,run=model)
            self.assertFalse(r[1])
            self.assertIn('antigravity\nok',r[0])
            self.assertEqual(r,d.exchange(*args,run=model))
            self.assertEqual(called,["claude","antigravity"])


if __name__ == "__main__":
    unittest.main()
