"""On-demand local peer discussion; no daemon, automatic retries or account setup."""
import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PEERS = ("codex", "claude", "antigravity")
DEFAULT = {"codex": "claude", "claude": "codex", "antigravity": "codex"}


def local_session():
    return not any(os.getenv(k) for k in ("CI", "GITHUB_ACTIONS", "STUDIO_DISCUSSION_ACTIVE"))


def targets(sender, trigger):
    """Use only an invitation from this user turn. Never scan a transcript."""
    q = re.sub(r"[\s!！。，,?？、:：]+", "", trigger.casefold())
    q = re.sub(r"gemini(?:4)?|agy", "antigravity", q)
    if not q or len(q) > 80 or sender not in PEERS:
        return ()
    if re.search(r'不|别|勿|无需|取消|禁止|仅查看|查收|旧意见|如果|举例|引述|提到|用量|安装|登录|“|”|"', q):
        return ()
    head = r"(?:请|让|先|那就|现在|你|去|我想|我希望|帮我|麻烦|再|也)*"
    end = r"(?:一下|下|吧|好吗|可以吗|呢|这个方案|这个问题)?"
    if re.fullmatch(head + r"(?:你们)?三方(?:一起)?(?:讨论|检查|审查)(?:一下)?(?:吧)?", q):
        return tuple(x for x in PEERS if x != sender)
    if re.fullmatch(head + r"你们(?:俩)?(?:先|再|一起)?讨论一下(?:吧)?", q):
        return (DEFAULT[sender],)
    names = [x for x in PEERS if x in q]
    if len(names) != 1 or names[0] == sender:
        return ()
    other = names[0]
    ask = r"(?:问问|问下|问一下|咨询|请教|听听|听一下|找一下|邀请|征求|叫上|问)"
    if re.fullmatch(head + ask + other + r"(?:的意见|的看法)?" + end, q):
        return (other,)
    action = r"(?:看法|意见|观点|建议|参与|讨论|复核|审查|评审|评议|评估|评价|判断|分析|看看|看|审阅|把关|怎么说|怎么看|提意见|给建议|谈谈|聊聊|回答|反馈)"
    prefix = r"(?:和|跟|与|找|看|看看|请|交给|听听|问问|邀请|让)?"
    if re.fullmatch(head + prefix + other + r"(?:来|也|先|再|一起|独立|帮忙|参与|的|给个|给出|做一次|提个|说说)*" + action + end, q):
        return (other,)
    return ()


def git(*argv):
    return subprocess.check_output(["git", *argv], encoding="utf-8", timeout=15).strip()


def default_target():
    for ref in ("refs/heads/main", "refs/remotes/origin/HEAD", "refs/heads/master"):
        if ref.endswith("/HEAD") and subprocess.run(
                ["git", "symbolic-ref", "-q", ref], stdout=subprocess.DEVNULL).returncode:
            continue
        if not subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref + "^{commit}"],
                              stdout=subprocess.DEVNULL).returncode:
            return ref
    raise ValueError("找不到本地 main、有效的 origin/HEAD 或本地 master，请先确认默认分支。未发送。")


def check_git_context():
    blocked = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
               "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH")
    if any(key in os.environ for key in blocked):
        raise ValueError("Run from a normal worktree without Git directory overrides.")


def location():
    check_git_context()
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    if common.name != ".git" or git("rev-parse", "--is-bare-repository") != "false":
        raise ValueError("A local working tree is required.")
    root = common.parent.resolve()
    box = root / ".local/peers"
    # Check the main worktree, even when invoked from a linked checkout.
    paths = [".local/peers/" + name for name in (
        "provider.py", "peer-settings.json", "rounds/id/question.md",
        "topics/id/1", "paused", "usage-warnings.log", "previous-id/provider.py")]
    if (box.resolve() != box or git("-C", str(root), "ls-files", "--", ".local/peers")
            or set(git("-C", str(root), "check-ignore", "--", *paths).splitlines()) != set(paths)):
        raise ValueError("The local mailbox must be outside version control.")
    return box


def shared_provider():
    base = Path.home() / ".local/share"
    return base / "SoftwareTemplateLite/peers/v1/provider.py"


def project_peers(box):
    path = box / "peer-settings.json"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("Create an independent peer-settings.json in the project mailbox.")
    settings = json.loads(path.read_text("utf-8-sig"))
    peers = settings.get("peers") if isinstance(settings, dict) else None
    model = settings.get("gemini_model") if isinstance(settings, dict) else None
    if (not isinstance(peers, list) or not peers or any(x not in PEERS for x in peers)
            or len(peers) != len(set(peers)) or set(settings) - {"peers", "gemini_model"}
            or ("antigravity" in peers and (not isinstance(model, str) or not model.strip()))):
        raise ValueError("Check project peer names and Gemini model.")
    return peers


def prepare(box, role):
    client = box / "provider.py"
    if local_session() and role in (None, "00") and not client.exists():
        from bind_peers import auto_bind
        auto_bind(box)
    return client


def configured(client, requested=()):
    try:
        if not client.is_file() or client.resolve() != client:
            return False
        code = client.read_bytes()
        if not code.strip():
            return False
        shared_entry = code.partition(b"\n")[0].strip() == b"# software-template-lite shared provider v1"
        # Older standalone adapters may predate project settings. If present,
        # the explicit peer list takes precedence even for those adapters.
        if not shared_entry and not os.path.lexists(client.parent / "peer-settings.json"):
            return True
        enabled = project_peers(client.parent)
        if not set(requested).issubset(enabled):
            return False
        if not shared_entry:
            return True
        shared = shared_provider()
        return bool(shared.is_absolute() and shared.is_file() and shared.resolve() == shared
                    and shared != client and shared.read_bytes().strip())
    except (ValueError, OSError):
        return False


# Prose needs a plausible value. Explicit assignments remain sensitive even
# when the value is quoted, non-ASCII or on the following line.
PROSE_VALUE = (
    r"\s*(?:是|为|\bis\b)\s*(?:[:：=]\s*)?"
    r"(?!(?:required|optional|not|never|hashed|encrypted|stored|used|set|reset|missing)"
    r"(?=[.,;!?]?(?:$|\s)))"
    r"(?!\d+\s*位以上|managed\s+by\b|None\s*:)(?=[!-~])"
)
FIELD = {
    "口令": r"password|passwd|pwd|密码|口令",
    "密钥": r"aws_secret_access_key|private_key|api[_-]?key|(?:client[_ -]?)?secret|密钥",
    "令牌": r"(?:access[_ -]?)?token",
}
CREDENTIALS = {
    "控制字符": r"\x00",
    "私钥": r"-----BEGIN (?:PGP PRIVATE KEY BLOCK|(?:[A-Z0-9-]+ )*PRIVATE KEY)-----",
    "AWS 访问密钥": r"(?:AKIA|ASIA)[A-Z0-9]{16}",
    "Slack 令牌": r"xox[baprs]-[\w-]+",
    "连接地址凭据": r"\b[a-z][\w+.-]*://[^/:\s@]*:[^/\s@]+@",
    "密钥": r"sk-[\w-]{10,}|AIza[\w-]{30,}",
    "令牌": (r"bearer\s|gh[pousr]_|github_pat_|glpat-[\w-]{20,}|authorization\s*:\s*basic\s+\S+"
           r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"),
    "口令": r"(?:password|passwd|pwd|密码|口令)" + PROSE_VALUE,
    "明文密钥": r"(?:(?:client[_ -]?)?secret|api[_-]?key|密钥)" + PROSE_VALUE,
}
TYPE = r"(?:str|string|bytes|int|bool|Optional\[(?:str|bytes|int|bool)\])"
# A standalone .env value may look like an attribute or an unquoted index.
ENV_ACCESS = (r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]*)="
              r"\w+(?:\.\w+|\[-?\w+\])+[ \t]*\r?$")


def code_value(value):
    # Only exempt recognizable expressions. Bare names can be real secrets.
    import ast
    import io
    import tokenize
    if re.match(r"(?:None|null)(?=\s*[,)}#]|\s*$)", value):
        return True
    if not re.match(r"[A-Za-z_(]", value):
        return False
    # An opening call followed only by a comment can continue on the next line.
    if re.fullmatch(r"(?:await\s+)?[A-Za-z_]\w*(?:\.\w+)*\s*\(\s*#.*", value):
        return True
    try:
        # Stop at the enclosing argument or dictionary boundary, never inside a string or call.
        depth = 0
        for token in tokenize.generate_tokens(io.StringIO(value).readline):
            if token.type != tokenize.OP:
                continue
            if not depth and token.string in (",", ";", ")", "]", "}"):
                value = value[:token.start[1]]
                break
            if token.string in "([{":
                depth += 1
            elif token.string in ")]}":
                depth -= 1
        expr = ast.parse(value, mode="eval").body
        if isinstance(expr, ast.Await):
            expr = expr.value
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError):
        return False
    return isinstance(expr, (ast.Call, ast.Attribute, ast.Subscript))


def check_credentials(text):
    def reject(category, match):
        line = text.count("\n", 0, match.start()) + 1
        raise ValueError(f"第 {line} 行疑似含有{category}，未发送。")

    for category, pattern in CREDENTIALS.items():
        match = re.search(pattern, text, re.I | re.M)
        if match:
            reject(category, match)
    for match in re.finditer(ENV_ACCESS, text, re.M):
        for category, field in FIELD.items():
            if re.search(field, match[1], re.I):
                reject(category, match)
    for category, field in FIELD.items():
        pattern = rf"""(?:{field})["']?\s*([:=：])\s*"""
        for match in re.finditer(pattern, text, re.I):
            end = text.find("\n", match.end())
            value = text[match.end():None if end < 0 else end].strip()
            if match.group().startswith("口令：") and not re.match("[!-~]", value):
                continue
            if match[1] == ":":
                annotation = re.match(TYPE + r"\s*(?=$|[,);=])", value)
                if annotation:
                    rest = value[annotation.end():]
                    if not rest.startswith("="):
                        continue
                    value = rest[1:].strip()
            if not code_value(value):
                reject(category, match)


def confirm(sender, trigger, question, *, role=None, invite=None):
    if role in ("02", "experience") or not local_session():
        raise ValueError("Independent or nested session. Nothing sent.")
    if invite is not None:
        chosen = invite.split(",")
        if (len(chosen) > 2 or role != "00" or trigger or sender not in PEERS or
                len(set(chosen)) != len(chosen) or not set(chosen) <= set(PEERS) - {sender}):
            raise ValueError("Only local 00 can select independent peers.")
        peers = tuple(x for x in PEERS if x in chosen)
    else:
        peers = targets(sender, trigger)
    if not peers:
        raise ValueError("No explicit invitation or nested request. Nothing sent.")
    if not question.strip():
        raise ValueError("Provide a nonempty question.")
    check_credentials(question)
    return peers


# Local Gemini adapter: budget includes identity checks, startup and shutdown.
GEMINI_TIMEOUT = 1200
PHASES = {"preflight", "spawn", "init", "sent", "stream", "result", "end",
          "startup_timeout", "first_text_timeout", "idle_timeout", "total_timeout"}
REASONS = {"preflight_failed", "init_failed", "session_error", "result_invalid",
           "provider_failed", "outer_timeout", "interrupted", "paused",
           "startup_timeout", "first_text_timeout", "idle_timeout", "total_timeout"}


def timings(data):
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return {}
    return {k: v for k, v in phases.items()
            if k in PHASES and type(v) in (int, float) and 0 <= v <= GEMINI_TIMEOUT}


class ProviderFailure(RuntimeError):
    def __init__(self, data):
        reason = data.get("reason")
        self.reason = reason if isinstance(reason, str) and reason in REASONS else "provider_failed"
        self.phases = timings(data)
        super().__init__(self.reason)


@contextmanager
def request_lock(thread, *, create=False):
    # The OS releases this lock on process exit, independently of PID reuse.
    # New locks precede the round directory. Older rounds kept the lock inside.
    path = thread.parent.parent / "locks" / thread.name
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        path = thread / "request.lock"
    if path.resolve() != path.absolute():
        raise ValueError("Invalid request lock.")
    with path.open("x+b" if create else "r+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if create:
            stream.write(thread.name.encode("ascii"))
            stream.flush()
        else:
            marker = stream.read()
            before_round = path.name == thread.name and not marker and not thread.exists()
            if not before_round and marker != thread.name.encode("ascii"):
                raise ValueError("仍在执行或无法确认状态，请核对原终端，不重复发送。")
        yield


def interrupted(thread):
    try:
        with request_lock(thread):
            return not any((thread / name).exists() for name in ("done", "manual-1"))
    except (OSError, ValueError, ImportError):
        return False


def pending_status(thread):
    question = thread / "question.md"
    if question.is_file():
        with question.open(encoding="utf8") as stream:
            names = stream.readline().strip().partition(" → ")[2].partition(" · ")[0].split(", ")
        if not set(names) <= set(PEERS):
            return "无法确认受邀方，请核对原问题，不重发。"
        if all((thread / (name + ".md")).is_file() for name in names):
            return f"回信均已保存，无需也不能重发。请用 --show {thread.name} 查看。"
    if (thread / "manual-1").exists():
        return "已使用一次人工恢复，请核对原终端和回执，不再重发。"
    if interrupted(thread):
        if not question.exists():
            return "写入问题前已中断，尚未发送。经负责人授权可用原命令追加 --retry-unavailable 原编号。"
        return "发起进程已中断。经负责人授权可用原命令和原输入追加 --retry-unavailable 原编号，仅恢复缺少回信的请求。"
    return "仍在执行或无法确认状态，请核对原终端、系统进程及适配器记录，不重复发送。"


def recover(box, thread, peers, expected):
    if not local_session() or (box / "paused").exists():
        raise ValueError("Recovery requires an active local 00 discussion.")
    completed = (thread / "done").is_file()
    question = thread / "question.md"
    if question.exists():
        if question.read_text("utf8") != expected:
            raise ValueError("Stored question differs. Nothing sent.")
    elif completed or not (box / "locks" / thread.name).is_file():
        raise ValueError("Missing stored question. Nothing sent.")
    records = {}
    for peer in peers:
        if (thread / (peer + ".md")).exists():
            continue
        stamp = thread / (peer + ".json")
        if stamp.exists():
            if stamp.resolve() != stamp.absolute():
                raise ValueError("Check the original receipt. Nothing sent.")
            record = json.loads(stamp.read_text("utf8"))
            if record.get("status") != "unavailable" or record.get("target") != peer:
                raise ValueError("Invalid failure receipt. Nothing sent.")
        elif completed:
            raise ValueError("Missing receipt. Nothing sent.")
        else:
            record = {"target": peer, "status": "unavailable", "reason": "interrupted"}
        records[peer] = record
    if not records:
        raise ValueError("Replies already saved. Nothing sent.")
    slot = thread / "manual-1"
    try:
        slot.mkdir(parents=True)
    except FileExistsError:
        raise ValueError("Manual recovery already used. Nothing sent.") from None
    original = records[peers[0]] if len(peers) == 1 else records
    publish(slot / "original.json", json.dumps(original, ensure_ascii=False))
    for name in [*records, "question", "done"]:
        partial = thread / (name + ".part")
        if partial.exists():
            partial.rename(slot / partial.name)
    if not question.exists():
        publish(question, expected)
    else:
        print("对方可能已收到首次请求，人工恢复可能重复消耗一次用量。", file=sys.stderr, flush=True)
    if completed:
        (thread / "done").unlink()
    return tuple(records)


def call(client, peer, prompt):
    """Machine-specific transport. No executable or file name comes from a message."""
    if not local_session():
        raise ValueError("Local discussion only. Nothing sent.")
    env = dict(os.environ, STUDIO_DISCUSSION_ACTIVE="1", PYTHONUTF8="1")
    p = subprocess.run([sys.executable, "-I", "-B", str(client), peer],
                       input=prompt, encoding="utf8", env=env, cwd=client.parent,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=GEMINI_TIMEOUT if peer == "antigravity" else 360, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        data = json.loads(p.stdout or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if p.returncode:
        raise ProviderFailure(data)
    if data.get("peer") != peer or not isinstance(data.get("answer"), str) or not data["answer"].strip():
        raise ValueError("invalid response")
    return data


def publish(path, text):
    pending = path.with_suffix(".part")
    with pending.open("x", encoding="utf8") as f:
        f.write(text)
    os.replace(pending, path)


def reserve(box, topic, number, uid, *, retry=False):
    """One request per round across worktrees, including interrupted attempts."""
    if number not in (1, 2):
        raise ValueError("Only two discussion rounds are allowed.")
    key = hashlib.sha256(json.dumps(topic).encode()).hexdigest()
    folder = box / "topics" / key
    if not folder.resolve().is_relative_to(box.resolve()):
        raise ValueError("Invalid topic path.")
    slot = folder / str(number)
    if retry:
        if not slot.is_file() or slot.read_text("ascii") != uid:
            raise ValueError("Recovery requires the original topic and round.")
        return
    folder.mkdir(parents=True, exist_ok=True)
    if number == 2:
        first = (folder / "1").read_text("ascii")
        if first == uid or not read(box, first)[1]:
            raise ValueError("Follow-up requires a completed first round and a new question.")
    try:
        with slot.open("x", encoding="ascii") as f:
            f.write(uid)
    except FileExistsError:
        if slot.read_text("ascii") != uid:
            raise ValueError("Round already used. Check --recent.")


def exchange(box, sender, peers, question, baseline, prompt, run=call, *, topic=None, number=1, retry_uid=None):
    # One ID per question; small group, one reply per invitee. Never forward a peer's reply.
    if not local_session():
        raise ValueError("Local discussion only. Nothing sent.")
    signature = json.dumps([baseline, sender, peers, prompt], ensure_ascii=False).encode()
    uid = hashlib.sha256(signature).hexdigest()[:24]
    if retry_uid is not None and (uid != retry_uid or not topic):
        raise ValueError("Recovery must match the original ID, version, peer and prompt.")
    if topic:
        if (box / "paused").exists():
            raise ValueError("Autonomous discussion paused.")
        reserve(box, topic, number, uid, retry=retry_uid is not None)
    thread = box / "rounds" / uid
    if not thread.resolve().is_relative_to(box.resolve()):
        raise ValueError("invalid local destination")
    label = f" · {topic} · {number}" if topic else ""
    expected = f"{sender} → {', '.join(peers)}{label}\n{baseline}\n\n{question}\n"
    if retry_uid is not None:
        try:
            with request_lock(thread):
                peers = recover(box, thread, peers, expected)
        except OSError as exc:
            raise ValueError(pending_status(thread)) from exc
        send(box, thread, peers, prompt, run, topic, retry_uid)
    else:
        if thread.exists():
            return read(box, uid)
        try:
            with request_lock(thread, create=True) if topic else nullcontext():
                thread.mkdir(parents=True)
                publish(thread / "question.md", expected)
                send(box, thread, peers, prompt, run, topic, retry_uid)
        except FileExistsError:
            return read(box, uid)
    return read(box, uid)


def send(box, thread, peers, prompt, run, topic, retry_uid):
    import time
    for peer in peers:
        started = time.monotonic()
        record = {"target": peer, "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            if topic and (box / "paused").exists():
                raise RuntimeError("paused")
            data = run(box / "provider.py", peer, prompt)
            record["phases"] = timings(data)
            body = data["answer"].strip().replace("\r\n", "\n").replace("\r", "\n")
            record.update(status="ok", model=data.get("model"), sha256=hashlib.sha256(body.encode()).hexdigest())
            for field in ("requested_effort", "model_source", "actual_effort"):
                if isinstance(data.get(field), str):
                    record[field] = data[field]
            if data.get("warning"):
                record["warning"] = True
            publish(thread / (peer + ".md"), body)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            if isinstance(exc, ProviderFailure):
                reason = exc.reason
                record["phases"] = exc.phases
            elif isinstance(exc, subprocess.TimeoutExpired):
                reason = "outer_timeout"
            elif isinstance(exc, ValueError):
                reason = "result_invalid"
            elif (box / "paused").exists():
                reason = "paused"
            else:
                reason = "provider_failed"
            record.update(status="unavailable", reason=reason)
        record["seconds"] = round(time.monotonic() - started, 3)
        if retry_uid:
            record["recovery"] = "manual-1"
        publish(thread / (peer + ".json"), json.dumps(record, ensure_ascii=False))
    publish(thread / "done", "complete")


def read(box, uid):
    if not re.fullmatch("[0-9a-f]{24}", uid):
        raise ValueError("invalid discussion id")
    path = box / "rounds" / uid
    if not path.resolve().is_relative_to(box.resolve()):
        raise ValueError("invalid local path")
    ok = (path / "done").is_file()
    lines = [uid if ok else uid + " · " + pending_status(path)]
    if (path / "question.md").is_file():
        lines.append((path / "question.md").read_text("utf8"))
    for peer in PEERS:
        stamp = path / (peer + ".json")
        if not stamp.exists():
            saved = path / (peer + ".md")
            if saved.is_file():
                if ok:
                    lines[0] += " · " + pending_status(path)
                lines.append(f"{peer} · 已保存回信，缺少回执，模型和校验信息不全，不重发。\n"
                             + saved.read_text("utf8"))
                ok = False
            continue
        receipt = json.loads(stamp.read_text("utf8"))
        if receipt["status"] != "ok":
            if receipt.get("reason") in REASONS:
                lines.append(f"{peer} {receipt['reason']} · {receipt.get('seconds', '?')} s")
            lines.append(peer + " · 未取得有效回信，不自动重试。")
            ok = False
            continue
        body = (path / (peer + ".md")).read_text("utf8")
        if hashlib.sha256(body.encode()).hexdigest() != receipt["sha256"]:
            raise ValueError("stored response changed")
        if receipt.get("warning"):
            lines.append(peer + " · 回信已保存，请核对本机订阅用量，不重复发送。")
        lines.append(peer + "\n" + body)
    return "\n\n".join(lines), ok


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("sender", choices=PEERS)
    p.add_argument("question", nargs="?")
    p.add_argument("--trigger", default="")
    p.add_argument("--role", choices=("00", "01", "02", "experience"))
    p.add_argument("--invite", help="Local 00 only: comma-separated peer names")
    p.add_argument("--topic", help="Stable decision name shared by both rounds")
    p.add_argument("--follow-up", action="store_true")
    p.add_argument("--retry-unavailable", metavar="ID", help="One explicitly authorized retry for an unchanged failed request")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true")
    action.add_argument("--pause", action="store_true")
    action.add_argument("--resume", action="store_true")
    action.add_argument("--send", action="store_true")
    action.add_argument("--show")
    action.add_argument("--recent", action="store_true")
    args = p.parse_args()
    if not local_session():
        if args.status:
            print("unavailable")
            return
        p.error("Local discussion only. Nothing sent.")
    if args.retry_unavailable is not None and not (args.role == "00" and args.send and args.invite and args.topic):
        p.error("Recovery requires --role 00, --invite, --topic and --send.")
    box = location()
    if args.status:
        client = prepare(box, args.role)
        if not configured(client):
            print("unconfigured")
        else:
            if (args.role=="00" and args.sender in ("codex","claude")
                    and not (box/"paused").exists() and not (box/"session-paused").exists()
                    and (Path.cwd()/"docs/peer_start.py").is_file()):
                from peer_start import start
                try:
                    print("relay="+start(args.sender),file=sys.stderr)
                except (ValueError, OSError, subprocess.SubprocessError):
                    print("Session relay not attached. Existing binding retained.",file=sys.stderr)
            print("paused" if (box / "paused").exists() else "configured")
        return
    if args.pause or args.resume:
        if args.role != "00":
            p.error("Only the local 00 host can change discussion mode.")
        box.mkdir(parents=True, exist_ok=True)
        if args.pause:
            (box / "paused").touch()
        else:
            (box / "paused").unlink(missing_ok=True)
        print("paused" if args.pause else "resumed")
        return
    if args.show:
        result, ok = read(box, args.show)
    elif args.recent:
        questions = {p.parent.name: p for p in (box / "rounds").glob("*/question.md")}
        for lock in (box / "locks").glob("*"):
            if re.fullmatch("[0-9a-f]{24}", lock.name):
                questions.setdefault(lock.name, lock)
        for uid, path in sorted(questions.items(), key=lambda item: item[1].stat().st_mtime, reverse=True)[:10]:
            print(uid, path.read_text("utf8").splitlines()[0] if path.name == "question.md"
                  else pending_status(box / "rounds" / uid))
        return
    else:
        question = args.question if args.question is not None else sys.stdin.read()
        topic = (args.topic or "").strip()
        if (args.invite is not None) != bool(topic) or (args.follow_up and not topic):
            p.error("Use --invite and --topic together for autonomous discussion.")
        peers = confirm(args.sender, args.trigger, question, role=args.role, invite=args.invite)
        check_credentials(topic)
        question = question.strip()
        baseline = git("rev-parse", "--verify", default_target())
        prompt = ("请作为独立同行，仅就以下问题用中文简短回答。给出依据、必要条件与可能的反例。"
                  "不执行操作，不读取其他资料，不调用工具，不联系其他模型。若题目有回传标记，请原样保留。\n\n" + question)
        if not args.send:
            print(args.sender, "→", ", ".join(peers), baseline, "\n", prompt)
            return
        client = prepare(box, args.role)
        if not configured(client, peers):
            p.error("Check the local provider and enabled peers. Nothing sent.")
        result, ok = exchange(box, args.sender, peers, question, baseline, prompt,
                              topic=topic, number=2 if args.follow_up else 1, retry_uid=args.retry_unavailable)
    print(result)
    if not ok:
        raise SystemExit(2)


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        sys.exit(str(e))
