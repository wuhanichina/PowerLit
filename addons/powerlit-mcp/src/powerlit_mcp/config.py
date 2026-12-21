"""The add-on never loads core Settings, .env or any implicit library."""

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    library: Path
    state: Path
    examples: Path | None = None
    outbox: Path | None = None
    access_db: Path | None = None

    def __post_init__(self):
        for name in ("library", "state", "examples", "outbox", "access_db"):
            value = getattr(self, name)
            if value is None and name in ("examples", "outbox", "access_db"):
                continue
            if not value or not Path(value).is_absolute():
                raise ValueError(f"{name} must be an absolute path")
            object.__setattr__(self, name, Path(value).resolve())
        if self.state.is_relative_to(self.library) or self.library.is_relative_to(self.state):
            raise ValueError("library and state must be separate trees")
        if self.examples and self.examples.is_relative_to(self.state):
            raise ValueError("keep example input outside the index")
        if self.access_db:
            if self.access_db.suffix not in (".db", ".sqlite"):
                raise ValueError("access_db requires a separate .db or .sqlite file")
            for root in (self.library, self.state, self.outbox, self.examples):
                if root and (
                    self.access_db.is_relative_to(root) or root.is_relative_to(self.access_db)
                ):
                    raise ValueError("access_db must be separate from data and sync directories")
        if self.outbox:
            for root in (self.library, self.state, self.examples):
                if root and (self.outbox.is_relative_to(root) or root.is_relative_to(self.outbox)):
                    raise ValueError("outbox, library, examples and state must be separate")

    @classmethod
    def load(cls, path: Path):
        with path.open("rb") as file:
            data = tomllib.load(file)
        if (
            set(data) - {"library", "state", "examples", "outbox", "access_db"}
            or not {"library", "state"} <= data.keys()
        ):
            raise ValueError("expected library, state and optional examples/outbox/access_db")
        return cls(**data)

    @property
    def database(self):
        return self.library / "metadata" / "papers.db"

    @property
    def corpus(self):
        return self.library / "json"
