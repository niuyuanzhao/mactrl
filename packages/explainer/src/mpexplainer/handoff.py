"""Transcript-bound, single-use concept handoff authorization."""

from __future__ import annotations

import math
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from mpcore.evidence import EvidenceStore
from mpcore.fs import sha256_hex

if TYPE_CHECKING:
    from mptranscripts import TranscriptPort

_TICKETS = "explainer.concept.tickets"
_DEDUP = "explainer.concept.dedup"
_DEDUP_SECONDS = 300
_DEDUP_LOCK = Lock()


@dataclass(frozen=True, slots=True)
class HandoffWitness:
    session_id: str
    turn_id: str
    concept_hash: str


@dataclass(frozen=True, slots=True)
class HandoffTicket:
    ticket_id: str
    witness: HandoffWitness


@dataclass(frozen=True, slots=True)
class DispatchDecision:
    allowed: bool
    reason: str


class ConceptHandoffCoordinator:
    """Issue grants from the trusted transcript port, never from client claims."""

    def __init__(self, evidence_store: EvidenceStore, *, ticket_ttl_seconds: float = 60) -> None:
        if (
            isinstance(ticket_ttl_seconds, bool) or not isinstance(ticket_ttl_seconds, (int, float))
            or not math.isfinite(ticket_ttl_seconds) or ticket_ttl_seconds <= 0
        ):
            raise ValueError("Ticket lifetime must be positive and finite")
        self._evidence = evidence_store
        self._ticket_ttl = ticket_ttl_seconds

    def authorize_from_transcript(
        self, transcript_port: TranscriptPort, session_id: str, turn_id: str, concept_text: str,
    ) -> HandoffTicket | None:
        if not all(isinstance(value, str) and value.strip() for value in (session_id, turn_id, concept_text)):
            return None
        concept = concept_text.strip()
        turns = transcript_port.get_turns(session_id, turn_id=turn_id, limit=2)
        if len(turns) != 1:
            return None
        turn = turns[0]
        if (
            turn.session_id != session_id or turn.turn_id != turn_id or turn.role != "user"
            or turn.verified is not True or concept not in turn.text
        ):
            return None
        witness = HandoffWitness(session_id, turn_id, sha256_hex(concept.encode("utf-8")))
        ticket_id = uuid4().hex
        try:
            recorded = self._evidence.record(_TICKETS, ticket_id, witness, ttl_seconds=self._ticket_ttl)
        except RuntimeError:
            return None
        if not recorded:
            return None
        return HandoffTicket(ticket_id, witness)

    def consume_for_dispatch(
        self, ticket_id: str, witness: HandoffWitness, dedup_key: str | None = None,
    ) -> DispatchDecision:
        """Claim a ticket and deduplicate its transcript turn; ignore the legacy key."""
        if not isinstance(ticket_id, str) or not ticket_id.strip() or type(witness) is not HandoffWitness:
            return DispatchDecision(False, "invalid_ticket")
        ticket = self._evidence.claim(_TICKETS, ticket_id, witness)
        if ticket.status != "claimed":
            return DispatchDecision(False, ticket.status)
        claimed = ticket.witness
        # Encode both fields unambiguously and seal the key as an unexpired tombstone.
        scope = f"{len(claimed.session_id)}:{claimed.session_id}{claimed.turn_id}"
        key = sha256_hex(scope.encode("utf-8", "surrogatepass"))
        with _DEDUP_LOCK:
            try:
                recorded = self._evidence.record(_DEDUP, key, None, ttl_seconds=_DEDUP_SECONDS)
            except RuntimeError:
                return DispatchDecision(False, "dedup_unavailable")
            if not recorded:
                status = self._evidence.match(_DEDUP, key, None).status
                return DispatchDecision(False, "duplicate" if status == "used" else "dedup_unavailable")
            sealed = self._evidence.claim(_DEDUP, key, None)
            if sealed.status != "claimed":
                return DispatchDecision(False, "dedup_unavailable")
        return DispatchDecision(True, "authorized")
