"""Durable local state for model-asset inventories and resumable transactions.

This module is intentionally independent of pipeline, network, and manifest
code.  Its records are caller-supplied JSON data, not evidence that the source
history is authentic or that any target directory has been inspected or
updated.  In particular, ``trusted=True`` is an explicit caller assertion,
not a verification performed here.

Mutations take the existing updater's stable POSIX ``flock`` lock and use its
fsync-backed atomic JSON replacement.  This coordinates cooperating processes
using the same local working directory; it does not provide cross-host locking,
remote compare-and-swap, or protection from writers that ignore the lock.

Callers coordinating a remote publication must additionally hold
``Model3DStateStore.publication_lease()`` continuously from before the remote
read/merge through publish or recovery.  The lease is a separate local lock
from per-method state locks; this module does not enforce lease ownership in
state methods and the lease does not protect against other hosts.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, NoReturn, Sequence

from updater.state import (
    StateAlreadyExistsError,
    StateLock,
    StateNotFoundError,
    StatePersistenceError,
    StateValidationError,
    atomic_write_json,
)

MODEL3D_STATE_SCHEMA_VERSION = 1
_TARGET_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_TARGET_PROGRESS = {"pending", "in_progress", "succeeded", "failed"}


def _fail(message: str) -> NoReturn:
    raise StateValidationError(message)


def _validate_json(value: Any, path: str = "value") -> None:
    """Reject Python-only values before they can enter persistent state."""

    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{path} must not contain non-finite numbers")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{path} contains a non-string object key")
            _validate_json(item, f"{path}.{key}")
        return
    _fail(f"{path} contains unsupported value type {type(value).__name__}")


def _normalize_json(value: Any) -> Any:
    """Return a detached JSON value with object keys in deterministic order."""

    if isinstance(value, dict):
        return {key: _normalize_json(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_normalize_json(item) for item in value]
    return value


def _validate_nonempty_string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{path} must be a non-empty string")
    return value


def _validate_inventory(value: Any, path: str, *, allow_empty: bool = True) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{path} must be an object keyed by bundle name")
    if not allow_empty and not value:
        _fail(f"{path} must contain at least one bundle")
    inventory: dict[str, Any] = {}
    for bundle_name, record in value.items():
        _validate_nonempty_string(bundle_name, f"{path} bundle name")
        if not isinstance(record, dict):
            _fail(f"{path}[{bundle_name!r}] must be an object")
        _validate_json(record, f"{path}[{bundle_name!r}]")
        inventory[bundle_name] = _normalize_json(record)
    return {name: inventory[name] for name in sorted(inventory)}


def _validate_target_digest(value: Any, path: str) -> str:
    if not isinstance(value, str) or _TARGET_DIGEST.fullmatch(value) is None:
        _fail(f"{path} must be a lowercase SHA-256 hex digest")
    return value


def _validate_target_digests(value: Any, path: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        _fail(f"{path} must be a list of target identity digests")
    digests = [
        _validate_target_digest(item, f"{path}[{index}]") for index, item in enumerate(value)
    ]
    if len(set(digests)) != len(digests):
        _fail(f"{path} contains duplicate target identity digests")
    return sorted(digests)


def validate_model3d_state(value: Any) -> dict[str, Any]:
    """Validate and canonicalize the on-disk model3d state envelope."""

    if not isinstance(value, dict):
        _fail("model3d state must be an object")
    expected_keys = {
        "schema_version",
        "region",
        "baseline",
        "inventory",
        "target_identities",
        "transactions",
    }
    if set(value) != expected_keys:
        _fail("model3d state has missing or unknown fields")
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != MODEL3D_STATE_SCHEMA_VERSION
    ):
        _fail("unsupported model3d state schema version")

    region = _validate_nonempty_string(value["region"], "region")
    baseline = value["baseline"]
    if not isinstance(baseline, dict) or set(baseline) != {"trusted", "source", "inventory"}:
        _fail("baseline must contain exactly trusted, source, and inventory")
    if baseline["trusted"] is not True:
        _fail("baseline is not explicitly marked trusted")
    source = baseline["source"]
    if not isinstance(source, dict) or not source:
        _fail("baseline source must be a non-empty record object")
    _validate_json(source, "baseline.source")

    inventory = _validate_inventory(value["inventory"], "inventory")
    baseline_inventory = _validate_inventory(baseline["inventory"], "baseline.inventory")
    if not set(baseline_inventory).issubset(inventory):
        _fail("inventory is missing bundles from the trusted baseline")
    target_identities = _validate_target_digests(value["target_identities"], "target_identities")
    target_identity_set = set(target_identities)

    transactions_value = value["transactions"]
    if not isinstance(transactions_value, dict):
        _fail("transactions must be an object keyed by transaction id")
    transactions: dict[str, Any] = {}
    pending_transactions = 0
    for transaction_id, transaction in transactions_value.items():
        _validate_nonempty_string(transaction_id, "transaction id")
        if not isinstance(transaction, dict) or set(transaction) != {
            "candidate",
            "target_progress",
            "status",
        }:
            _fail(f"transaction {transaction_id!r} has missing or unknown fields")
        candidate = _validate_inventory(
            transaction["candidate"], f"transaction {transaction_id!r}.candidate", allow_empty=False
        )
        progress_value = transaction["target_progress"]
        if not isinstance(progress_value, dict) or not progress_value:
            _fail(f"transaction {transaction_id!r} must have at least one target")
        progress: dict[str, str] = {}
        for digest, status in progress_value.items():
            checked_digest = _validate_target_digest(
                digest, f"transaction {transaction_id!r} target identity"
            )
            if checked_digest not in target_identity_set:
                _fail(f"transaction {transaction_id!r} references an unknown target identity")
            if not isinstance(status, str) or status not in _TARGET_PROGRESS:
                _fail(f"transaction {transaction_id!r} has invalid target progress")
            progress[checked_digest] = status
        status = transaction["status"]
        if not isinstance(status, str) or status not in {"pending", "completed"}:
            _fail(f"transaction {transaction_id!r} has invalid transaction status")
        if status == "pending":
            pending_transactions += 1
        if status == "completed" and any(item != "succeeded" for item in progress.values()):
            _fail(f"completed transaction {transaction_id!r} has unfinished targets")
        if status == "completed" and not set(candidate).issubset(inventory):
            _fail(f"completed transaction {transaction_id!r} is missing candidate bundles")
        transactions[transaction_id] = {
            "candidate": candidate,
            "target_progress": {digest: progress[digest] for digest in sorted(progress)},
            "status": status,
        }
    if pending_transactions > 1:
        _fail("model3d state may contain at most one pending publication")

    return {
        "schema_version": MODEL3D_STATE_SCHEMA_VERSION,
        "region": region,
        "baseline": {
            "trusted": True,
            "source": _normalize_json(source),
            "inventory": baseline_inventory,
        },
        "inventory": inventory,
        "target_identities": target_identities,
        "transactions": {key: transactions[key] for key in sorted(transactions)},
    }


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key {key!r}")
        result[key] = value
    return result


class Model3DStateStore:
    """Read and update one explicitly bootstrapped local model3d state file.

    The parent directory must already exist.  ``load`` never creates history;
    callers must use :meth:`bootstrap` with an explicit trusted baseline and
    provenance record.  Bundle deltas are additive/overwriting by bundle key:
    bundles omitted from an increment remain in historical inventory.

    Transaction candidates are deltas.  They remain persisted while pending,
    including after a failed target update or process restart.  A candidate is
    merged into inventory only by the explicit :meth:`complete_transaction`
    call, and only after every listed target is marked ``succeeded``.  That
    status is still caller-supplied and does not independently verify a target.
    """

    def __init__(self, path: os.PathLike[str] | str) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")
        self.publication_lease_path = self.path.with_name(f".{self.path.name}.publication.lock")

    def publication_lease(self) -> StateLock:
        """Return an exclusive local lease for one complete publication attempt.

        Coordinators must use ``with store.publication_lease():`` around the
        entire remote read/merge/publish sequence (and recovery).  The lease
        uses a different lock file from each method's state lock, so state
        methods may safely be called while it is held.  It only coordinates
        cooperating processes on this host; it is not a distributed lock, and
        this store does not require callers to hold it for ordinary mutations.
        """

        return StateLock(self.publication_lease_path)

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read()
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        except FileNotFoundError as exc:
            raise StateNotFoundError(f"model3d state is absent: {self.path}") from exc
        except OSError as exc:
            raise StatePersistenceError(
                f"failed to read model3d state at {self.path}: {exc}"
            ) from exc
        except (UnicodeError, ValueError, TypeError) as exc:
            raise StateValidationError(f"invalid model3d state at {self.path}: {exc}") from exc
        return validate_model3d_state(value)

    def _write_unlocked(self, value: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_model3d_state(value)
        atomic_write_json(self.path, normalized, validate_model3d_state)
        return normalized

    def load(self) -> dict[str, Any]:
        """Load a validated snapshot; absence and corruption are errors."""

        with StateLock(self.lock_path):
            return self._read_unlocked()

    def bootstrap(
        self,
        *,
        region: str,
        baseline: dict[str, Any],
        source: dict[str, Any],
        trusted: bool,
        target_digests: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Explicitly initialize state from a caller-trusted baseline.

        Even an empty baseline is allowed only through this explicit method.
        Existing files, including corrupt ones, are never overwritten.
        """

        if trusted is not True:
            _fail("bootstrap requires the explicit trusted=True assertion")
        region = _validate_nonempty_string(region, "region")
        checked_inventory = _validate_inventory(baseline, "baseline")
        if not isinstance(source, dict) or not source:
            _fail("bootstrap source must be a non-empty record object")
        _validate_json(source, "source")
        checked_targets = _validate_target_digests(target_digests, "target_digests")
        initial = validate_model3d_state(
            {
                "schema_version": MODEL3D_STATE_SCHEMA_VERSION,
                "region": region,
                "baseline": {
                    "trusted": True,
                    "source": source,
                    "inventory": checked_inventory,
                },
                "inventory": checked_inventory,
                "target_identities": checked_targets,
                "transactions": {},
            }
        )
        with StateLock(self.lock_path):
            if self.path.exists() or self.path.is_symlink():
                raise StateAlreadyExistsError(f"model3d state already exists: {self.path}")
            return self._write_unlocked(initial)

    def record_target_identities(
        self, target_digests: Sequence[str], *, trusted: bool
    ) -> dict[str, Any]:
        """Independently enroll digest-only targets after trusted mirror validation.

        ``trusted=True`` is an explicit caller assertion, not a validation this
        method performs.  Callers must independently verify the complete target
        set against the trusted mirror before enrolling it.  New identities
        cannot be added while a publication is pending.
        """

        if trusted is not True:
            _fail("target enrollment requires the explicit trusted=True assertion")
        checked_targets = _validate_target_digests(target_digests, "target_digests")
        with StateLock(self.lock_path):
            current = self._read_unlocked()
            existing = set(current["target_identities"])
            additions = set(checked_targets) - existing
            if additions and any(
                transaction["status"] == "pending"
                for transaction in current["transactions"].values()
            ):
                _fail("cannot enroll targets while a publication is pending")
            merged = sorted(existing | set(checked_targets))
            if merged == current["target_identities"]:
                return current
            current["target_identities"] = merged
            return self._write_unlocked(current)

    def apply_inventory_delta(self, delta: dict[str, Any]) -> dict[str, Any]:
        """Reject direct inventory writes outside a completed publication transaction.

        Retained as a clear failure for older callers; inventory may only be
        advanced by :meth:`complete_transaction` after every target succeeds.
        """

        _fail("direct inventory deltas are disabled; complete a successful transaction instead")

    def begin_transaction(
        self,
        transaction_id: str,
        candidate: dict[str, Any],
        target_digests: Sequence[str],
        *,
        retry: bool = False,
    ) -> dict[str, Any]:
        """Persist a resumable candidate and pending progress for each target.

        New transactions must use the complete, independently enrolled target
        set. Repeating an identical transaction id/candidate/target set is a
        no-op.  ``retry=True`` may reset progress only for an existing pending
        transaction with the same id, candidate, and exact target set.  A
        different transaction cannot start until the existing publication is
        completed.
        """

        transaction_id = _validate_nonempty_string(transaction_id, "transaction_id")
        checked_candidate = _validate_inventory(candidate, "candidate", allow_empty=False)
        checked_targets = _validate_target_digests(target_digests, "target_digests")
        if type(retry) is not bool:
            _fail("retry must be a boolean")
        if not checked_targets:
            _fail("a transaction must name at least one target identity")
        with StateLock(self.lock_path):
            current = self._read_unlocked()
            trusted_targets = set(current["target_identities"])
            if not set(checked_targets).issubset(trusted_targets):
                _fail("transaction references a target identity not independently enrolled")
            existing = current["transactions"].get(transaction_id)
            if existing is not None:
                if existing["candidate"] != checked_candidate:
                    _fail(
                        f"transaction id {transaction_id!r} was already used for different content"
                    )
                same_targets = sorted(existing["target_progress"]) == checked_targets
                if existing["status"] == "completed":
                    if not same_targets or retry:
                        _fail(
                            f"completed transaction {transaction_id!r} cannot be retried or changed"
                        )
                    return current
                if not same_targets:
                    _fail(f"pending transaction {transaction_id!r} cannot change its target set")
                if not retry:
                    return current
                reset_progress = {digest: "pending" for digest in checked_targets}
                if existing["target_progress"] == reset_progress:
                    return current
                existing["target_progress"] = reset_progress
                return self._write_unlocked(current)
            if retry:
                _fail(
                    "retry requires an existing pending transaction with the same id and candidate"
                )
            if checked_targets != current["target_identities"]:
                _fail("a new transaction must use the complete independently enrolled target set")
            if any(
                transaction["status"] == "pending"
                for transaction in current["transactions"].values()
            ):
                _fail("another publication is already pending")
            current["transactions"][transaction_id] = {
                "candidate": checked_candidate,
                "target_progress": {digest: "pending" for digest in checked_targets},
                "status": "pending",
            }
            return self._write_unlocked(current)

    def update_target_progress(
        self, transaction_id: str, target_digest: str, status: str
    ) -> dict[str, Any]:
        """Record caller-reported progress without finalizing the transaction."""

        transaction_id = _validate_nonempty_string(transaction_id, "transaction_id")
        target_digest = _validate_target_digest(target_digest, "target_digest")
        if not isinstance(status, str) or status not in _TARGET_PROGRESS:
            _fail(f"status must be one of {sorted(_TARGET_PROGRESS)}")
        with StateLock(self.lock_path):
            current = self._read_unlocked()
            transaction = current["transactions"].get(transaction_id)
            if transaction is None:
                _fail(f"unknown transaction id {transaction_id!r}")
            if target_digest not in transaction["target_progress"]:
                _fail(f"target {target_digest!r} is not part of transaction {transaction_id!r}")
            previous = transaction["target_progress"][target_digest]
            if transaction["status"] == "completed":
                if previous == status:
                    return current
                _fail(f"completed transaction {transaction_id!r} cannot be changed")
            if previous == status:
                return current
            transaction["target_progress"][target_digest] = status
            return self._write_unlocked(current)

    def complete_transaction(self, transaction_id: str) -> dict[str, Any]:
        """Explicitly commit a candidate after all targets report success.

        This is the only operation that makes a transaction terminal. Repeated
        completion calls are idempotent; incomplete or failed work stays pending.
        """

        transaction_id = _validate_nonempty_string(transaction_id, "transaction_id")
        with StateLock(self.lock_path):
            current = self._read_unlocked()
            transaction = current["transactions"].get(transaction_id)
            if transaction is None:
                _fail(f"unknown transaction id {transaction_id!r}")
            if transaction["status"] == "completed":
                return current
            if any(progress != "succeeded" for progress in transaction["target_progress"].values()):
                _fail(f"transaction {transaction_id!r} still has unfinished targets")
            merged = dict(current["inventory"])
            merged.update(transaction["candidate"])
            current["inventory"] = merged
            transaction["status"] = "completed"
            return self._write_unlocked(current)


__all__ = [
    "MODEL3D_STATE_SCHEMA_VERSION",
    "Model3DStateStore",
    "validate_model3d_state",
]
