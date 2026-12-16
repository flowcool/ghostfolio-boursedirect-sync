"""Private review files and advisory locks.

The operator edits approvals between runs. Locks coordinate runtime writers;
byte checks detect observed edits, not arbitrary-editor compare-and-swap.
"""

import fcntl
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import yaml

from ghostfolio_boursedirect_sync.models import (
    ReviewDocument,
    ReviewJournal,
    ReviewState,
)
from ghostfolio_boursedirect_sync.review_codec import (
    decode_review,
    encode_review,
    validate_document,
)
from ghostfolio_boursedirect_sync.review_values import fingerprint


def read_yaml(data: bytes) -> dict[str, Any]:
    """YAML with duplicate rejection and only true/false boolean tokens.

    Compose scalar nodes directly: this avoids global SafeLoader mutations and
    preserves literal yes without interpreting true as operator authority.
    """
    def value(node: yaml.Node, approval: bool = False) -> Any:
        if isinstance(node, yaml.MappingNode):
            result: dict[str, Any] = {}
            for key_node, item in node.value:
                if not isinstance(key_node, yaml.ScalarNode):
                    raise RuntimeError("Review YAML keys must be strings")
                key = key_node.value
                if key in result:
                    raise RuntimeError("Duplicate review YAML key")
                result[key] = value(item, key in ("approve", "decision"))
            return result
        if isinstance(node, yaml.SequenceNode):
            return [value(item) for item in node.value]
        if not isinstance(node, yaml.ScalarNode):
            raise RuntimeError("Invalid review YAML node")
        if node.tag.endswith(":null"):
            return None
        if node.tag.endswith(":bool"):
            return {"true": True, "false": False}.get(node.value, node.value)
        if node.tag.endswith(":int"):
            if not re.fullmatch(r"[0-9]+", node.value):
                if approval:
                    return node.value
                raise RuntimeError("Unsupported review integer")
            return int(node.value)
        if not node.tag.endswith(":str"):
            if approval and node.tag.endswith((":float", ":timestamp")):
                return node.value
            raise RuntimeError("Review numbers must use quoted plain-decimal text")
        return node.value

    try:
        root = yaml.compose(data, Loader=yaml.SafeLoader)
        result = value(root) if root is not None else None
    except (yaml.YAMLError, RecursionError, ValueError):
        raise RuntimeError("Invalid review YAML") from None
    if not isinstance(result, dict):
        raise RuntimeError("Review must be a keyed YAML document")
    return result


def safe_path(path: Path, inputs: Sequence[Path]) -> None:
    """Reject links, public permissions and any input/output inode alias."""
    if not path.is_absolute():
        path = path.absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise RuntimeError("Review paths must not contain symlinks")
    if not path.parent.is_dir():
        raise RuntimeError("Review parent directory is missing")
    parent = path.parent.stat()
    parent_mode = stat.S_IMODE(parent.st_mode)
    if parent.st_uid != os.getuid() or parent_mode & 0o700 != 0o700 or parent_mode & 0o027:
        raise RuntimeError("Review parent requires 0750 or 0700 permissions")
    if path.exists():
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o037 or info.st_nlink != 1
                or not info.st_mode & 0o400 or not info.st_mode & 0o200):
            raise RuntimeError("Review files require private readable writable regular files")
    for source in inputs:
        if (source.is_dir() and path.resolve().is_relative_to(source.resolve())) or path.resolve() == source.resolve() or (
                path.exists() and source.exists() and os.path.samefile(path, source)):
            raise RuntimeError("Review output overlaps an input")


def file_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def open_review(filename: str, input_files: Sequence[str]) -> ReviewState:
    path = Path(filename).absolute()
    journal_path = Path(str(path) + ".journal.yaml")
    state_path = Path(str(path) + ".state.yaml")
    lock_path = Path(str(path) + ".lock")
    inputs = [Path(item).absolute() for item in input_files]
    for target in (path, state_path, journal_path, lock_path):
        safe_path(target, inputs)
    fd = open_lock(lock_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original, journal_original = file_bytes(path), file_bytes(journal_path)
        state_original = file_bytes(state_path)
        evidence: dict[str, Any] = read_yaml(state_original) if state_original is not None else {
            "version": 1, "current": None, "previous": None, "aliases": {}, "rebuild cooldown": 0}
        if state_original is not None and set(evidence) - {"journal sha256", "pending journal sha256"} != {
                "version", "current", "previous", "aliases", "rebuild cooldown"}:
            raise RuntimeError("Invalid private review state")
        bound_journal = evidence.get("journal sha256")
        pending_journal = evidence.get("pending journal sha256")
        observed_journal = sha256(journal_original).hexdigest() if journal_original is not None else None
        if (bound_journal is not None or pending_journal is not None) and observed_journal not in (
                bound_journal, pending_journal if pending_journal is not None else bound_journal):
            raise RuntimeError("Review journal missing or changed; retain recovery evidence")
        if original is None and state_original is not None:
            raise RuntimeError("Review view missing with existing private state")
        document: dict[str, Any] = read_yaml(original) if original is not None else {"version": 1, "proposals": {}}
        journal = (read_yaml(journal_original) if journal_original is not None
                   else {"version": 1, "entries": {}})
        decoded = decode_review(document, evidence)
        if journal.get("version") not in (1, 2):
            raise RuntimeError("Invalid review journal version")
        validate_document({**journal, "version": 1}, "entries")
        for key in decoded["proposals"]:
            evidence["aliases"].setdefault(key, key)
        for item in decoded["proposals"].values():
            legacy_key = fingerprint([item["source event"], item["destination account"], item["activity id"]])
            evidence["aliases"].setdefault(legacy_key, item["key"])
        return {"path": path, "journal_path": journal_path, "inputs": inputs, "lock": fd,
                "original": original, "journal_original": journal_original,
                "document": decoded, "journal": cast(ReviewJournal, journal), "state_path": state_path,
                "state_original": state_original, "evidence": evidence}
    except BaseException:
        os.close(fd)
        raise


def close_review(state: ReviewState) -> None:
    os.close(state["lock"])


def assert_unchanged(state: ReviewState) -> None:
    for target, original in ((state["path"], state["original"]),
                             (state["state_path"], state["state_original"]),
                             (state["journal_path"], state["journal_original"])):
        safe_path(target, state["inputs"])
        if file_bytes(target) != original:
            raise RuntimeError("Review or journal changed during this run; writes blocked")


def open_lock(path: Path) -> int:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    try:
        os.fchmod(fd, 0o640)
    except BaseException:
        os.close(fd)
        raise
    return fd


def atomic_bytes(path: Path, data: bytes) -> bytes:
    fd, temporary = tempfile.mkstemp(prefix=".activity-review-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o640)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return data


def atomic_yaml(path: Path, document: Mapping[str, object]) -> bytes:
    return atomic_bytes(path, yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode())


def publish_review(state: ReviewState, document: ReviewDocument) -> None:
    assert_unchanged(state)
    view = encode_review(document)
    previous = state["evidence"]["current"]
    # Keep the prior view until its successor is durable. A crash can leave
    # the operator view one generation behind, with recoverable decisions.
    if previous and previous["view"]["generation"] == view["generation"]:
        previous = state["evidence"]["previous"]
    evidence = {**state["evidence"], "previous": previous,
                "current": {"view": view, "document": deepcopy(document)}}
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence
    assert_unchanged(state)
    state["original"] = atomic_yaml(state["path"], view)
    state["document"] = document


def publish_journal(state: ReviewState) -> None:
    assert_unchanged(state)
    # Stage the exact successor hash before replacing the journal. A crash at
    # either boundary accepts only the bound predecessor or exact successor.
    journal_bytes = yaml.safe_dump(state["journal"], sort_keys=False, allow_unicode=True).encode()
    digest = sha256(journal_bytes).hexdigest()
    evidence = {**state["evidence"], "pending journal sha256": digest}
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence
    state["journal_original"] = atomic_bytes(state["journal_path"], journal_bytes)
    evidence = {key: value for key, value in evidence.items() if key != "pending journal sha256"}
    evidence["journal sha256"] = digest
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence
