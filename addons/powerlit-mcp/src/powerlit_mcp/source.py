"""Read PowerLit artifacts through registered paths. Never instantiate IndexStore."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def normalize_doi(value: str | None) -> str:
    # Compatible with services/library_layout.py; preserve records that have no DOI.
    return re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip().lower()
    ).strip()


def path_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.replace("\\", "/")).casefold()


def relative_key(name: str) -> str:
    key = path_key(name)
    marker = "/literature/json/"
    if marker in key:
        key = key.rsplit(marker, 1)[1]
    else:
        key = key.removeprefix("literature/").removeprefix("json/")
    if ":" in key or any(x in ("", ".", "..") for x in key.split("/")):
        raise ValueError("unsafe_path")
    return key


@dataclass
class Material:
    kind: str
    text: str
    version: str
    info: dict
    pages: list = field(default_factory=list)


@dataclass
class Paper:
    id: str
    metadata: dict
    materials: list[Material] = field(default_factory=list)


class DoiMismatch(ValueError):
    def __init__(self, artifact_doi):
        super().__init__("doi_mismatch")
        self.artifact_doi = artifact_doi


def readonly_rows(cfg: Config):
    db = cfg.database.resolve(strict=True)
    if not db.is_relative_to(cfg.library) or not db.stat().st_size:
        raise ValueError("invalid metadata database")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("PRAGMA trusted_schema=OFF")
        c.row_factory = sqlite3.Row
        columns = {r[1] for r in c.execute("PRAGMA table_info(papers)")}
        required = {"dedupe_key", "doi", "title", "parsed_json_path"}
        if not required <= columns:
            raise ValueError("unsupported papers table")
        keys = required | (
            columns
            & {
                "source_title",
                "authors_json",
                "year",
                "volume",
                "issue",
                "pages",
                "analysis_json_path",
                "paper_card_json_path",
                "gbt7714_citation",
            }
        )
        # Only the fixed allowlist above is interpolated. Close the read transaction before file I/O.
        return [
            dict(row)
            for row in c.execute(
                "SELECT " + ",".join(sorted(keys)) + " FROM papers ORDER BY dedupe_key"
            )
        ]


def analysis_body(fields: dict) -> str:
    lines = []
    for name in (
        "research_problem",
        "power_system_context",
        "methods",
        "data_and_case_studies",
        "key_findings",
        "limitations",
        "relevance",
        "keywords",
        "evidence_items",
        "caution",
    ):
        value = fields.get(name)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                item = " ".join(str(item.get(k) or "") for k in ("claim", "support"))
            if isinstance(item, str) and item.strip().lower() not in (
                "",
                "unknown",
                "unknown unknown",
            ):
                lines.append(f"{name}: {item.strip()}")
    return "\n\n".join(lines)


def read_material(path: Path, kind: str, paper: Paper) -> Material | None:
    before = path.stat()
    raw = path.read_bytes()
    after = path.stat()
    if (before.st_mtime_ns, before.st_size, before.st_ino) != (
        after.st_mtime_ns,
        after.st_size,
        after.st_ino,
    ):
        raise ValueError("changing_file")
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid_json") from exc
    if not isinstance(obj, dict):
        raise ValueError("invalid_record")
    record = obj.get("record") if kind == "card" else obj
    if not isinstance(record, dict):
        raise ValueError("missing_record")
    doi = normalize_doi(record.get("doi"))
    if doi != paper.metadata["doi"]:
        raise DoiMismatch(doi)
    if (
        not doi
        and (record.get("title") or "").strip().casefold()
        != paper.metadata["title"].strip().casefold()
    ):
        raise ValueError("title_mismatch")
    if kind == "original":
        if (
            path.name.casefold().endswith(("-analysis.json", "-card.json", ".proofread.json"))
            or any(k in obj for k in ("analysis", "card_version", "example", "source_text_excerpt"))
            or obj.get("content_format") not in (None, "markdown_transcription")
        ):
            raise ValueError("unexpected_original")
        text = obj.get("content")
        if (
            not isinstance(text, str)
            or not text.strip()
            or text.strip().lstrip("# ").strip() == paper.metadata["title"].strip()
        ):
            raise ValueError("empty_original")
        pages = obj.get("pages") or obj.get("page_map") or []
        info = {key: obj.get(key) for key in ("generation_mode", "content_format", "page_count")}
        info["text_sha256"] = digest(text.encode())
        return Material(kind, text, digest(raw), info, pages if isinstance(pages, list) else [])
    fields = obj.get("analysis")
    if not isinstance(fields, dict):
        raise ValueError("missing_analysis")
    text = analysis_body(fields)
    if not text:
        return None
    info = {k: obj.get(k) for k in ("model", "provider", "generated_at", "card_version")}
    info.update(source_basis=fields.get("source_basis"), artifact=kind, source_link="unverified")
    # Legacy PowerLit does not persist the exact revision used by the model.
    return Material("analysis", text, digest(raw), info)


def writing_examples(path: Path | None) -> dict[str, list]:
    items = {}
    if path is None:
        return items
    with path.open(encoding="utf-8-sig") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            if (
                not isinstance(row, dict)
                or set(row) != {"doi", "text", "purpose", "provenance", "source_version"}
                or not all(isinstance(v, str) and v.strip() for v in row.values())
            ):
                raise ValueError("invalid curated example")
            items.setdefault(normalize_doi(row["doi"]), []).append(row)
    return items


class PowerLitSourceReader:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.counts = Counter()
        self.issues = Counter()
        self.details = []
        self.files = {}
        root = cfg.corpus.resolve(strict=True)
        if not root.is_dir() or not root.is_relative_to(cfg.library):
            raise ValueError("invalid JSON root")
        self.root = root
        for path in root.rglob("*.json"):
            key = path_key(path.relative_to(root).as_posix())
            if key in self.files:
                raise ValueError("ambiguous relative paths")
            self.files[key] = path
        self.counts["json_files"] = len(self.files)

    def path(self, name):
        key = relative_key(name)
        if key not in self.files:
            raise ValueError("missing_file")
        path = self.files[key].resolve(strict=True)
        if not path.is_relative_to(self.root):
            raise ValueError("unsafe_path")
        return path, key

    def papers(self, *, reuse=None):
        seen = set()
        used = set()
        examples = writing_examples(self.cfg.examples)
        for row in readonly_rows(self.cfg):
            doi = normalize_doi(row["doi"])
            key = "doi:" + doi if doi else row["dedupe_key"]
            if not key or key in seen:
                raise ValueError("missing or duplicate identity")
            seen.add(key)
            pid = digest(key.encode())
            self.counts["papers"] += 1
            if reuse and reuse(pid, row, examples.get(doi, [])):
                examples.pop(doi, None)
                continue
            meta = {
                k: row.get(k)
                for k in (
                    "title",
                    "year",
                    "source_title",
                    "volume",
                    "issue",
                    "pages",
                    "gbt7714_citation",
                )
            }
            try:
                authors = json.loads(row.get("authors_json") or "[]")
            except ValueError:
                authors = []
                self.issues["bad_authors"] += 1
            meta.update(doi=doi, authors=authors)
            paper = Paper(pid, meta)
            for kind, column in (
                ("original", "parsed_json_path"),
                ("analysis", "analysis_json_path"),
                ("card", "paper_card_json_path"),
            ):
                if not row.get(column):
                    continue
                relative = None
                self.counts["registered_" + kind] += 1
                try:
                    path, relative = self.path(row[column])
                    used.add(relative)
                    mat = read_material(path, kind, paper)
                except (OSError, ValueError, AttributeError, TypeError) as exc:
                    reason = (
                        str(exc)
                        if isinstance(exc, ValueError) and re.fullmatch("[a-z_]+", str(exc))
                        else "read_error"
                    )
                    self.issues[kind + "_" + reason] += 1
                    self.details.append(
                        {
                            "paper_id": paper.id,
                            "registered_doi": doi,
                            "artifact_doi": getattr(exc, "artifact_doi", None),
                            "kind": kind,
                            "problem": reason,
                            "relative_path": relative,
                        }
                    )
                    continue
                if mat:
                    paper.materials.append(mat)
                    self.counts[kind] += 1
                    if kind == "original":
                        self.counts["without_doi"] += int(not doi)
                        self.counts["with_page_data"] += int(bool(mat.pages))
                        self.counts["over_8000"] += int(len(mat.text) > 8000)
                        self.counts["characters"] += len(mat.text)
                else:
                    self.counts["empty_" + kind] += 1
            original = next((m for m in paper.materials if m.kind == "original"), None)
            for ex in examples.pop(doi, []):
                if original is None or ex["source_version"] != original.version:
                    self.issues["stale_example"] += 1
                    self.details.append(
                        {
                            "paper_id": paper.id,
                            "registered_doi": doi,
                            "kind": "writing",
                            "problem": "stale_example",
                        }
                    )
                    continue
                info = {k: ex[k] for k in ("purpose", "provenance", "source_version")}
                paper.materials.append(Material("writing", ex["text"], digest(canonical(ex)), info))
                self.counts["writing"] += 1
            yield paper
        self.counts["unregistered_json"] = len(self.files) - len(used)
        if examples:
            self.issues["unknown_example"] = sum(map(len, examples.values()))

    def scan(self):
        for _ in self.papers():
            pass
        return self.summary()

    def summary(self):
        return {"counts": dict(self.counts), "issues": dict(self.issues)}
