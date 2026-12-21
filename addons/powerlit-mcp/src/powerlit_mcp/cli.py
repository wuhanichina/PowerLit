"""CLI for the independent PowerLit add-on. No automatic ingestion at import time."""

import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from .config import Config
from .indexing import build, create
from .retrieval import Library
from .source import PowerLitSourceReader, readonly_rows


def parser():
    app = argparse.ArgumentParser(prog="powerlit-mcp", description="PowerLit 本机只读文献检索")
    app.add_argument("--config", type=Path, required=True, help="独立 TOML 配置文件")
    sub = app.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查源库、FTS5 及索引状态")
    scan = sub.add_parser("scan", help="只读核对题录和解析文件")
    scan.add_argument(
        "--list-issues", action="store_true", help="输出本机核查明细，不通过 MCP 提供"
    )
    cmd = sub.add_parser("build", help="在独立目录构建完整新快照")
    cmd.add_argument(
        "--allow-skips", action="store_true", help="允许跳过核验失败的材料并发布合格部分"
    )
    sub.add_parser("status", help="查看当前索引代号与覆盖情况")
    sync = sub.add_parser("sync", help="本机双目录同步一批，优先续传未确认批次")
    sync.add_argument(
        "--confirm-deletes", action="store_true", help="确认传播已从题录移除的论文或正文登记"
    )
    sync.add_argument("--interval", type=int, default=0, help="持续检查间隔秒数，0 表示仅运行一次")
    sync.add_argument("--verify-all", action="store_true", help="重新核验所有源文件内容")
    sub.add_parser("history", help="按构建时间列出本机保留的索引版本")
    sub.add_parser("restore", help="从最后确认的文献集合重新构建本机接收端")
    q = sub.add_parser("query", help="按短语或 DOI 查询")
    q.add_argument("phrase")
    q.add_argument("--kind", choices=["original", "analysis", "writing"], default="original")
    q.add_argument("--limit", type=int, default=5)
    for name in ["doi", "venue", "section"]:
        q.add_argument("--" + name)
    q.add_argument("--year-from", type=int)
    q.add_argument("--year-to", type=int)
    sub.add_parser("paper", help="读取题录及版本").add_argument("identifier")
    read = sub.add_parser("read", help="读取原文及上下文")
    read.add_argument("id")
    read.add_argument("--radius", type=int, default=0)
    server = sub.add_parser("serve", help="本机 MCP 服务")
    server.add_argument("--transport", choices=["stdio", "http", "oauth"], default="stdio")
    access = sub.add_parser("access", help="本机管理项目授权和连接").add_subparsers(
        dest="op", required=True
    )
    access.add_parser("apply", help="原子应用完整授权规则").add_argument("policy", type=Path)
    access.add_parser("list", help="列出连接及生效状态")
    for cmd in ("issue", "revoke", "enable"):
        access.add_parser(cmd).add_argument("name")
    server.add_argument("--port", type=int, default=8876)
    return app


def run(args):
    cfg = Config.load(args.config)
    library = Library(cfg)
    match args.command:
        case "access":
            from .permissions import Policy, Store

            store = Store(cfg.access_db)
            if args.op == "apply":
                return store.apply(Policy.model_validate_json(args.policy.read_bytes()))
            if args.op == "list":
                return store.listing()
            if args.op == "issue":
                return store.issue(args.name)
            return store.enable(args.name, args.op == "enable")
        case "doctor":
            with closing(sqlite3.connect(":memory:")) as c:
                create(c)
            if not cfg.corpus.is_dir():
                raise ValueError("missing JSON root")
            return {
                "papers": len(readonly_rows(cfg)),
                "fts5": True,
                "sqlite": sqlite3.sqlite_version,
                "index": library.status() if (cfg.state / "CURRENT").exists() else None,
            }
        case "scan":
            source = PowerLitSourceReader(cfg)
            result = source.scan()
            if args.list_issues:
                result["details"] = source.details
            return result
        case "build":
            return build(
                cfg,
                allow_skips=args.allow_skips,
                progress=lambda i, n: print(f"papers={i} chunks={n}", file=sys.stderr, flush=True),
            )
        case "status":
            return library.status()
        case "sync":
            from .sync import sync

            if args.interval < 0 or (args.interval and args.confirm_deletes):
                raise ValueError("nonnegative interval required; confirm deletions in a single run")
            if args.interval:
                runs = 0
                while True:
                    try:
                        result = sync(cfg, verify_all=args.verify_all or runs % 20 == 0)
                        runs += 1
                        print(json.dumps(result, ensure_ascii=False), flush=True)
                    except (OSError, sqlite3.OperationalError) as exc:
                        print(
                            f"retrying after {args.interval}s: {exc}", file=sys.stderr, flush=True
                        )
                    time.sleep(args.interval)
            return sync(cfg, confirm_deletes=args.confirm_deletes, verify_all=args.verify_all)
        case "history":
            from .sync import history

            return history(cfg)
        case "restore":
            from .sync import restore

            return restore(cfg)
        case "paper":
            return library.paper(args.identifier)
        case "read":
            return library.read(args.id, args.radius)
        case "query":
            return library.lookup(
                args.phrase,
                args.kind,
                args.limit,
                doi=args.doi,
                venue=args.venue,
                section=args.section,
                year_from=args.year_from,
                year_to=args.year_to,
            )
        case "serve":
            from .server import serve

            return serve(
                library, args.transport, args.port, os.environ.get("POWERLIT_MCP_TOKEN", "")
            )


def main():
    args = parser().parse_args()
    try:
        result = run(args)
        if result is not None:
            print(json.dumps(result, indent=2, ensure_ascii=False))
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"powerlit-mcp: {exc}", file=sys.stderr)
        return 1
    return 0
