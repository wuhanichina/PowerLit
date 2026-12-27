"""On-demand local peer discussion; no daemon, automatic retries or account setup."""
import argparse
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


def location():
    if any(os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        raise ValueError("Run from a normal worktree without Git directory overrides.")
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
    if role in (None, "00") and not client.exists() and not os.getenv("STUDIO_DISCUSSION_ACTIVE"):
        from bind_peers import auto_bind
        auto_bind(box)
    return client


def configured(client, requested=()):
    if not client.is_file() or client.resolve() != client:
        return False
    with client.open("rb") as stream:
        if stream.readline().strip() != b"# software-template-lite shared provider v1":
            return True
    try:
        enabled = project_peers(client.parent)
    except (ValueError, OSError):
        return False
    if not set(requested).issubset(enabled):
        return False
    shared = shared_provider()
    return shared.is_absolute() and shared.is_file() and shared.resolve() == shared and shared != client


def confirm(sender, trigger, question, *, role=None, invite=None):
    if role in ("02", "experience") or os.getenv("STUDIO_DISCUSSION_ACTIVE"):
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
    if not question.strip() or re.search(
        r"(?i)\x00|(?:password|api[_-]?key|access_token)\s*[:=]|-----BEGIN |sk-[\w-]{10,}|bearer\s|ghp_|github_pat_", question
    ):
        raise ValueError("Provide a nonempty question without credentials.")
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


def recover(box, thread, uid, sender, peers, baseline, question, topic, number):
    # A terminal failure can be manually retried once. Never reopen active sends.
    if len(peers) != 1 or not topic or (box / "paused").exists() or any(
            os.getenv(k) for k in ("STUDIO_DISCUSSION_ACTIVE", "CI", "GITHUB_ACTIONS")):
        raise ValueError("Recovery requires one local 00 peer and an active topic.")
    peer = peers[0]
    stamp = thread / (peer + ".json")
    if (not (thread / "done").is_file() or (thread / (peer + ".md")).exists()
            or not stamp.is_file() or stamp.resolve() != stamp.absolute()):
        raise ValueError("Missing, active or answered request. Nothing sent.")
    record = json.loads(stamp.read_text("utf8"))
    if record.get("status") != "unavailable" or record.get("target") != peer:
        raise ValueError("Only a terminal unavailable receipt can be recovered.")
    expected = f"{sender} → {peer} · {topic} · {number}\n{baseline}\n\n{question}\n"
    if (thread / "question.md").read_text("utf8") != expected:
        raise ValueError("Stored question differs. Nothing sent.")
    slot = thread / "manual-1"
    slot.mkdir()
    publish(slot / "original.json", json.dumps(record, ensure_ascii=False))
    if not (thread / "done").is_file() or (thread / (peer + ".md")).exists() or json.loads(
            stamp.read_text("utf8")) != record:
        raise ValueError("Request changed during recovery. Nothing sent.")
    (thread / "done").unlink()


def call(client, peer, prompt):
    """Machine-specific transport. No executable or file name comes from a message."""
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


def reserve(box, topic, number, uid):
    """One request per round across worktrees, including interrupted attempts."""
    if number not in (1, 2):
        raise ValueError("Only two discussion rounds are allowed.")
    key = hashlib.sha256(json.dumps(topic).encode()).hexdigest()
    folder = box / "topics" / key
    if not folder.resolve().is_relative_to(box.resolve()):
        raise ValueError("Invalid topic path.")
    folder.mkdir(parents=True, exist_ok=True)
    if number == 2:
        first = (folder / "1").read_text("ascii")
        if first == uid or not read(box, first)[1]:
            raise ValueError("Follow-up requires a completed first round and a new question.")
    slot = folder / str(number)
    try:
        with slot.open("x", encoding="ascii") as f:
            f.write(uid)
    except FileExistsError:
        if slot.read_text("ascii") != uid:
            raise ValueError("Round already used. Check --recent.")


def exchange(box, sender, peers, question, baseline, prompt, run=call, *, topic=None, number=1, retry_uid=None):
    import time
    # One ID per question; small group, one reply per invitee. Never forward a peer's reply.
    signature = json.dumps([baseline, sender, peers, prompt], ensure_ascii=False).encode()
    uid = hashlib.sha256(signature).hexdigest()[:24]
    if retry_uid is not None and (uid != retry_uid or len(peers) != 1 or not topic):
        raise ValueError("Recovery must match the original ID, version, peer and prompt.")
    if topic:
        if (box / "paused").exists():
            raise ValueError("Autonomous discussion paused.")
        reserve(box, topic, number, uid)
    thread = box / "rounds" / uid
    if not thread.resolve().is_relative_to(box.resolve()):
        raise ValueError("invalid local destination")
    if retry_uid is not None:
        recover(box, thread, uid, sender, peers, baseline, question, topic, number)
    else:
        try:
            thread.mkdir(parents=True)
        except FileExistsError:
            return read(box, uid)
        label = f" · {topic} · {number}" if topic else ""
        publish(thread / "question.md", f"{sender} → {', '.join(peers)}{label}\n{baseline}\n\n{question}\n")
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
            for field in ("requested_effort", "model_source"):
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
    return read(box, uid)


def read(box, uid):
    if not re.fullmatch("[0-9a-f]{24}", uid):
        raise ValueError("invalid discussion id")
    path = box / "rounds" / uid
    if not path.resolve().is_relative_to(box.resolve()):
        raise ValueError("invalid local path")
    if not (path / "done").exists():
        return uid + " · 尚无完整回信，请查原记录，不重复发送。", False
    lines = [uid, (path / "question.md").read_text("utf8")]
    ok = True
    for peer in PEERS:
        stamp = path / (peer + ".json")
        if not stamp.exists():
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
    if args.retry_unavailable is not None and not (args.role == "00" and args.send and args.invite and args.topic):
        p.error("Recovery requires --role 00, --invite, --topic and --send.")
    box = location()
    if args.status:
        client = prepare(box, args.role)
        if not configured(client):
            print("unconfigured")
        else:
            print("paused" if (box / "paused").exists() else "configured")
        return
    if args.pause or args.resume:
        if args.role != "00" or os.getenv("STUDIO_DISCUSSION_ACTIVE"):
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
        for path in sorted((box / "rounds").glob("*/question.md"), key=lambda f: f.stat().st_mtime, reverse=True)[:10]:
            print(path.parent.name, path.read_text("utf8").splitlines()[0])
        return
    else:
        question = (args.question if args.question is not None else sys.stdin.read()).strip()
        topic = (args.topic or "").strip()
        if (args.invite is not None) != bool(topic) or (args.follow_up and not topic):
            p.error("Use --invite and --topic together for autonomous discussion.")
        peers = confirm(args.sender, args.trigger, question, role=args.role, invite=args.invite)
        baseline = git("rev-parse", "--verify", "refs/heads/main")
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
