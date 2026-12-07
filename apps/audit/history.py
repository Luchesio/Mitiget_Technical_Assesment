"""Append-only, hash-chained finding history.

Writers must hold the finding's row lock (``SELECT ... FOR UPDATE``) – the service layer
always does – which serialises ``sequence`` numbers and the hash chain per finding.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from django.utils import timezone

from apps.audit.models import Finding, FindingHistory

GENESIS_HASH = "0" * 64


def _canonical(entry: dict[str, Any]) -> str:
    """Deterministic JSON: sorted keys, no whitespace – identical bytes on every machine."""
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)


def _entry_payload(
    *,
    finding_id,
    sequence: int,
    event_type: str,
    from_state: str,
    to_state: str,
    actor_id,
    reason: str,
    changes: dict,
    created_at,
) -> dict[str, Any]:
    return {
        "finding_id": str(finding_id),
        "sequence": sequence,
        "event_type": event_type,
        "from_state": from_state,
        "to_state": to_state,
        "actor_id": str(actor_id),
        "reason": reason,
        "changes": changes,
        "created_at": created_at.isoformat(),
    }


def compute_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(payload)).encode("utf-8")).hexdigest()


def append_history(
    *,
    finding: Finding,
    actor,
    event_type: str,
    from_state: str = "",
    to_state: str = "",
    reason: str = "",
    changes: dict | None = None,
) -> FindingHistory:
    """Append one entry to the finding's ledger (caller must be inside the locking transaction)."""
    changes = json.loads(_canonical(changes or {}))  # normalise dates/UUIDs to JSON types
    last = FindingHistory.objects.filter(finding_id=finding.pk).order_by("-sequence").values("sequence", "hash").first()
    sequence = last["sequence"] + 1 if last else 1
    prev_hash = last["hash"] if last else GENESIS_HASH
    created_at = timezone.now()
    payload = _entry_payload(
        finding_id=finding.pk,
        sequence=sequence,
        event_type=event_type,
        from_state=from_state,
        to_state=to_state,
        actor_id=actor.pk,
        reason=reason,
        changes=changes,
        created_at=created_at,
    )
    return FindingHistory.objects.create(
        tenant_id=finding.tenant_id,
        finding_id=finding.pk,
        sequence=sequence,
        event_type=event_type,
        from_state=from_state,
        to_state=to_state,
        actor_id=actor.pk,
        reason=reason,
        changes=changes,
        created_at=created_at,
        prev_hash=prev_hash,
        hash=compute_hash(prev_hash, payload),
    )


@dataclass
class ChainVerification:
    valid: bool
    entries_checked: int
    head_hash: str
    first_broken_sequence: int | None = None
    problem: str = ""


def verify_chain(finding: Finding) -> ChainVerification:
    """Recompute every hash; report the first entry that does not match."""
    expected_prev = GENESIS_HASH
    expected_seq = 1
    count = 0
    for entry in FindingHistory.objects.filter(finding_id=finding.pk).order_by("sequence").iterator():
        count += 1
        if entry.sequence != expected_seq:
            return ChainVerification(False, count, expected_prev, entry.sequence, "sequence gap (entry deleted?)")
        if entry.prev_hash != expected_prev:
            return ChainVerification(False, count, expected_prev, entry.sequence, "prev_hash does not link")
        payload = _entry_payload(
            finding_id=entry.finding_id,
            sequence=entry.sequence,
            event_type=entry.event_type,
            from_state=entry.from_state,
            to_state=entry.to_state,
            actor_id=entry.actor_id,
            reason=entry.reason,
            changes=entry.changes,
            created_at=entry.created_at,
        )
        if compute_hash(entry.prev_hash, payload) != entry.hash:
            return ChainVerification(False, count, expected_prev, entry.sequence, "content was modified")
        expected_prev = entry.hash
        expected_seq += 1
    return ChainVerification(True, count, expected_prev)
