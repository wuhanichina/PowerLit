"""One host-authorized research round. No task assignment, write or network tools."""

from collections.abc import Callable
from dataclasses import dataclass

from .owner import Options, call, need


@dataclass(frozen=True)
class Citation:
    """A verified location, deliberately omitting original text and task credentials."""

    paper_id: str
    version: str
    part: int
    fragment_id: str
    source_grant_id: str
    paragraph: int
    page: int | None
    section: str
    char_range: tuple[int, int]
    text_sha256: str

    @classmethod
    def from_item(cls, item):
        return cls(
            item["paper_id"],
            item["version"],
            item["part"],
            item["fragment_id"],
            item["source_grant_id"],
            item["paragraph"],
            item["page"],
            item["section"],
            tuple(item["char_range"]),
            item["text_sha256"],
        )


class ReadingRound:
    """Create one instance per reader, connection, task and round, never shared.

    The trusted host supplies a live scope check and an authorized read transport.
    scope() returns a nonempty revision bound to the actor, connection, task and round
    while active, and must change on revocation or reassignment, even if later restored.
    The host also checks authorization atomically when accepting the final submission.
    """

    def __init__(self, query: Callable, scope: Callable[[], str], *, options=None):
        self._query = query
        self._scope = scope
        self._options = options or Options()
        self._revision = scope()
        need(isinstance(self._revision, str) and self._revision, "inactive_round")
        self._proofs = {}

    def _active(self):
        need(self._revision == self._scope(), "inactive_round")

    def _send(self, packet):
        self._active()
        return self._query(packet)

    def read(self, name, arguments):
        self._active()
        result = call(name, arguments, self._send, options=self._options)
        self._active()
        if name in ("fetch", "context"):
            rows = [result["metadata"]] if name == "fetch" else result["items"]
            for row in rows:
                label = f"{row['paper_id']}.{row['version']}.{row['part']}"
                self._proofs[(label, result["receipt"])] = Citation.from_item(row)
        return result

    def recheck(self, refs):
        """Verify each (passage id, receipt) pair against this round, then refetch.

        Return original citations and fresh verification receipts in input order.
        No partial result is released when any reference or live scope has changed.
        """
        self._active()
        need(isinstance(refs, list) and 1 <= len(refs) <= 50, "invalid_citations")
        evidence = []
        seen = set()
        for ref in refs:
            need(
                type(ref) is dict
                and set(ref) == {"id", "receipt"}
                and all(isinstance(k, str) for k in ref.values()),
                "invalid_citations",
            )
            key = (ref["id"], ref["receipt"])
            need(key in self._proofs and ref["id"] not in seen, "unknown_citation")
            seen.add(ref["id"])
            evidence.append((key, self._proofs[key]))
        checked = []
        for (label, receipt), saved in evidence:
            current = call("fetch", {"id": label}, self._send, options=self._options)
            need(
                Citation.from_item(current["metadata"]) == saved and current["receipt"] != receipt,
                "citation_changed",
            )
            checked.append((saved, current["receipt"]))
        self._active()
        return checked
