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
import peer_start


def environment(**changes):
    # Restoring an empty environment variable in Windows can remove Git config values.
    return patch.object(os, "environ", dict(os.environ, **changes))


class Discussion(unittest.TestCase):
    def setUp(self):
        # Emulate the initiating desktop only inside an isolated test home.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = environment(HOME=home.name, USERPROFILE=home.name, LOCALAPPDATA=home.name,
                          CI="", GITHUB_ACTIONS="", STUDIO_DISCUSSION_ACTIVE="")
        env.start()
        self.addCleanup(env.stop)

    def test_relay_requires_explicit_pair_before_invoking_host(self):
        from types import SimpleNamespace
        box = Path.home() / "project/.local/peers"
        box.mkdir(parents=True)
        provider = box / "provider.py"
        provider.write_text("raise AssertionError('not a real provider')", "utf8")
        settings = box / "peer-settings.json"
        host = d.shared_provider().with_name("resident.py")
        host.parent.mkdir(parents=True)
        host.write_text("raise AssertionError('not a real host')", "utf8")
        with patch.object(peer_start, "os", SimpleNamespace(name="nt", getenv=os.getenv)), \
             patch.object(d, "location", return_value=box), \
             patch.object(subprocess, "run") as register, \
             patch.object(subprocess, "check_output", return_value="paired") as join:
            self.assertTrue(d.configured(provider, ["claude"]))
            self.assertEqual(peer_start.start("codex"), "unconfigured")
            for bad in ('{', '{"peers":"codex,claude"}', '{"peers":["claude"]}',
                        '{"peers":{"codex":true,"claude":true}}', '{"peers":["codex","claude","codex"]}'):
                settings.write_text(bad, "utf8")
                self.assertFalse(d.configured(provider, ["codex"]))
                self.assertEqual(peer_start.start("claude"), "unconfigured")
            settings.write_text('{"peers":["codex","claude"]}', "utf8")
            for name in (None, "", "antigravity"):
                self.assertEqual(peer_start.start(name), "unavailable")
            for marker in ("paused", "session-paused"):
                (box / marker).touch()
                self.assertEqual(peer_start.start("codex"), "paused")
                (box / marker).unlink()
            provider.write_bytes(b"")
            self.assertEqual(peer_start.start("claude"), "unconfigured")
            register.assert_not_called()
            join.assert_not_called()
            provider.write_text("# local adapter", "utf8")
            (box / "live").mkdir()
            self.assertEqual(peer_start.start("codex"), "paired")
            self.assertEqual(register.call_args.args[0][-3], "register")
            self.assertEqual(join.call_args.args[0][-2:], ["join", "codex"])

    def test_local_only(self):
        home = Path.home()
        box = home / "project/.local/peers"
        shared = d.shared_provider()
        shared.parent.mkdir(parents=True)
        shared.write_text("raise AssertionError('must not execute')", "utf8")
        self.assertEqual(d.confirm("codex", "请claude复核", "review", role="01"), ("claude",))
        for flag in ("CI", "GITHUB_ACTIONS", "STUDIO_DISCUSSION_ACTIVE"):
            with self.subTest(flag=flag), environment(**{flag: "1"}):
                binder.auto_bind(box)
                with self.assertRaises(ValueError):
                    binder.bind(box)
                client = d.prepare(box, "00")
                self.assertFalse(box.exists())
                with patch.object(d, "location", side_effect=AssertionError("opened mailbox")):
                    self.assertEqual(peer_start.start("codex"), "unavailable")
                    for action in ("--status", "--send", "--pause", "--resume"):
                        argv = ["discuss.py", "codex", "--role", "00", action]
                        with patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                             patch.object(sys, "stdout") as out:
                            if action == "--status":
                                d.main()
                                out.write.assert_any_call("unavailable")
                            else:
                                with self.assertRaises(SystemExit):
                                    d.main()
                with self.assertRaises(ValueError):
                    d.confirm("codex", "请claude复核", "review", role="01")
                with patch.object(d.subprocess, "run", side_effect=AssertionError("started peer")):
                    with self.assertRaises(ValueError):
                        d.call(client, "claude", "review")
                    with self.assertRaises(ValueError):
                        d.exchange(box, "codex", ("claude",), "q", "base", "prompt")
                self.assertFalse(box.exists())

    def test_github_tokens(self):
        for kind in ("p", "o", "u", "s", "r"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "令牌"):
                d.check_credentials("gh" + kind + "_" + "x" * 36)

    def test_env_access_values(self):
        for sample in ("password=hunter2.xyz", "password=Tr0ub4dor[3]",
                       "  export DB_PASSWORD=hunter2.xyz", "SECRET_BACKUP=abc[3]",
                       "TOKEN_V2=alpha.beta", "APP_API_KEY_1=data[key]"):
            with self.subTest(sample=sample), self.assertRaisesRegex(ValueError, "第 2 行"):
                d.check_credentials("intro\n" + sample + "\r\nend")
        for sample in ("connect(password=config.password)", "    password=config.password,",
                       "password = config.password", "self.token=identity['token']",
                       'password=os.environ["DB_PASSWORD"]', "secret=os.urandom(32).hex()",
                       "self.token=identity[3]", "HOST=example.org"):
            with self.subTest(sample=sample):
                d.check_credentials(sample)

    def test_literal_credentials(self):
        for sample in ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI", "PRIVATE_KEY=abc",
                       "Authorization: Basic dXNlcjpwdw==",
                       "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
                       "glpat-abcdefghijklmnopqrst", "AIzaSyA1234567890abcdefghijklmnopqrstuv",
                       "password=abc", '"token": "abc"', 'TOKEN="private"',
                       'secret=abcdef', 'password: str = "abc"', 'token=\n"abc"'):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                d.check_credentials(sample)

    def test_code_and_prose(self):
        for sample in ("token = digest(encode(before))", "secret = (directory / 'hmac').read_bytes()",
                       "secret=os.urandom(32).hex()", "self.token=identity['token']",
                       "if secret is None:", "def event(self, n, secret=None, **extra):",
                       "def login(password: str):", "password = input()",
                       'password = os.environ["DB_PASSWORD"]', "密码是 8 位以上", "token: string",
                       "secret is managed by the vault", '"私钥": r"-----BEGIN ",'):
            with self.subTest(sample=sample):
                d.check_credentials(sample)

    def test_embedded_credentials(self):
        for sample in ('client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])',
                       "call(token=self.token)", "connect(user=u, password=cfg.password, port=1)",
                       "f(secret=get_secret(), x=1)", "    api_key=os.getenv('K'),",
                       'json = {"token": self.token}', "'token': data['token'],",
                       "const token = process.env.TOKEN;", "token = await vault.read()",
                       "password: string;", "token = digest(  # 调用跨行，参数在后续行",
                       "f(token=digest('),', x), y=1)"):
            with self.subTest(sample=sample):
                d.check_credentials(sample)
        for sample in ("call(token='abc')", 'f(x, password="hunter2", y=1)',
                       "call(secret=abcdef)", '{"token": "abc", "x": f(1)}',
                       "password='a', x=f(1)", "secret=abc, y=g()", "token='abc'  # f()",
                       "password=hunter2 os.getenv()", "password=(hunter2)", "password=('hunter2')",
                       "password=abc(def", "password=p@ss(1)", "token=await hunter2"):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                d.check_credentials(sample)

    def test_private_key_headers(self):
        for kind in ("PGP PRIVATE KEY BLOCK", "PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY",
                     "OPENSSH PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "DSA PRIVATE KEY"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "私钥"):
                d.check_credentials(f"-----BEGIN {kind}-----")
        for kind in ("CERTIFICATE", "PUBLIC KEY", "PGP PUBLIC KEY BLOCK"):
            with self.subTest(kind=kind):
                d.check_credentials(f"-----BEGIN {kind}-----")

    def test_credentials(self):
        for sample, category in (
                ("password is hunter2", "口令"), ("密码是 hunter2", "口令"),
                ("passwd=hunter2", "口令"), ("pwd: hunter2", "口令"),
                ("密码为 hunter2", "口令"), ("password is: hunter2", "口令"),
                ("密钥是 abcdef123", "密钥"), ("secret is abcdef123", "密钥"),
                ("AKIAIOSFODNN7EXAMPLE", "AWS"), ("secret=abcdef", "密钥"),
                ("postgres://u:pw@h/db", "连接地址"), ("xoxb-1-2-abc", "Slack"),
                ('{"client_secret":"abcdef"}', "密钥"), ('{"password":"abcdef"}', "口令"),
                ("密码：abcdef", "口令"), ("口令是abcdef", "口令"), ("token: abcdef", "令牌"),
                ("api_key=abcdef", "密钥"), ("bearer abcdef", "令牌"),
                ("-----BEGIN PRIVATE KEY-----", "私钥"), ("github_pat_abcdef", "令牌")):
            with self.subTest(sample=sample), self.assertRaisesRegex(ValueError, "第 2 行.*" + category) as err:
                d.confirm("claude", "三方讨论", "intro\n" + sample)
            self.assertNotIn(sample, str(err.exception))
            self.assertNotRegex(str(err.exception), "hunter2|abcdef")
        for text in ("密码重置流程怎么设计", "密码是否需要定期更换", "password is required",
                     "密码是必填项吗", "口令是交接和沉淀两种", "这个口令是什么意思",
                     "密码是不是要加密存储", "密码是用户自己设置的",
                     "password is not stored in plain text", "password is optional",
                     "password is hashed with bcrypt", "def login(token: str) -> None:",
                     "token: Optional[str] = None", "本项目两个口令：沉淀、交接",
                     "access token 的有效期取多久", "postgres://localhost/db"):
            self.assertTrue(d.confirm("claude", "三方讨论", text))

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
            before = set((box / "rounds").iterdir())
            with self.assertRaises(subprocess.CalledProcessError) as blocked:
                sp([*host, "--invite", "claude", "--topic", "长文", "--send"], other,
                   "\npassword is hunter2")
            self.assertIn("第 2 行", blocked.exception.stderr)
            self.assertNotIn("hunter2", blocked.exception.stderr)
            self.assertEqual(set((box / "rounds").iterdir()), before)
            self.assertFalse((box / "topics").exists())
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
