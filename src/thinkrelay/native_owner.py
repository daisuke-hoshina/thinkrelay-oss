"""Owner-side intake of a single opaque notification. No credential or model interface."""

from dataclasses import dataclass, field
import hmac
from pathlib import Path
import re
from typing import Callable

from . import connect
from .adapter import digest, encode
from .governance import Governance
from .native_lifecycle import Intake
from .validation import Hold


def require(ok, reason):
    if not ok:
        raise Hold(reason, "native")


@dataclass(frozen=True)
class Receiver:
    """Bind trusted, local inputs once. Only the notice ID crosses the receiving boundary.

    The reservation authorizes one local acknowledgement, never a turn. The owner
    supplies the session check and a non-secret, never-reused login generation.
    """

    gate: Governance = field(repr=False)
    role: str
    adapter: str
    registration_id: str = field(repr=False)
    session_id: str = field(repr=False)
    key: str = field(repr=False)
    current_session: Callable[[], str] = field(repr=False)
    intake: Intake = field(repr=False)

    @property
    def address(self):
        return dict(project_id=self.gate.ledger.project_id, role=self.role,
                    registration_id=self.registration_id)

    def _binding(self):
        generation = self.intake.generation()
        require(type(generation) is str and re.fullmatch("[0-9a-f]{64}", generation),
                "native_generation_unverified")
        return digest(encode(["owner-receipt-v1", self.address, self.adapter,
                              digest(self.session_id.encode()), generation]))

    def scope(self, request_id, notice_id):
        """For the local approval record, before publishing a notice."""
        require(type(notice_id) is str and re.fullmatch("[0-9a-f]{64}", notice_id),
                "native_wrong_notice")
        return dict(project_id=self.gate.ledger.project_id, task_id=self.role,
                    request_id=request_id, target=self.adapter, operation="native-receipt",
                    data_ref=self._binding(), input_ref=notice_id)

    def _verify(self, binding):
        require(self.current_session() == self.session_id, "native_unverified_peer")
        require(self._binding() == binding, "login_changed")

    def bind(self, decision_id, run_id) -> Callable[[str], dict]:
        """Return a one-ID receiver tied to an existing local reservation, not a dispatcher."""
        root = Path(self.gate.ledger.project["root"])
        proof = dict(self.address, session_id=self.session_id, key=self.key)

        def reservation(claimed):
            status = self.gate.status(decision_id)
            require(status["limit"] == 1 and status["budget"] == 0
                    and status["hold_reason"] == ("execution_unknown" if claimed else None)
                    and len(status["runs"]) == 1, "native_reservation_unverified")
            run = status["runs"][0]
            require(run["run_id"] == run_id and run["state"] == ("unknown" if claimed else "reserved"),
                    "native_reservation_unverified")
            return run["job"]

        job = reservation(False)
        notice = job["input_ref"]
        expected = dict(self.scope(job["request_id"], notice), case="ack", attempt=1, cost=0)
        require(job == expected, "native_reservation_unverified")

        def recheck():
            self._verify(expected["data_ref"])
            require(reservation(True) == expected, "native_reservation_unverified")

        def acknowledge(key, bound):
            # The ledger has already atomically consumed the reservation. If a
            # check now fails or the reply is lost, leave it unknown; never replay.
            require(key == run_id and bound == expected, "native_reservation_unverified")
            reply = connect.owner_ack(root, dict(proof, notice_id=notice), recheck)
            require(reply["status"] == "acknowledged" and not reply["duplicate"]
                    and not reply["launch_authorized"], "native_delivery_unverified")
            require(notice not in connect.execute(root, "resume", proof)["pending"],
                    "native_delivery_unverified")
            recheck()
            return dict(run_id=key, external_id=notice, artifact_ref=expected["data_ref"],
                        evidence_ref=digest(encode([key, notice])), cost=0,
                        checked=True, expected_count=1, actual_count=1, exit_code=0)

        def receive():
            require(reservation(False) == expected, "native_reservation_unverified")
            self._verify(expected["data_ref"])
            current = connect.execute(root, "status", dict(project_id=expected["project_id"],
                                                           role=self.role))
            require(current["status"] == "registered" and current["adapter"] == self.adapter
                    and current["registration_id"] == self.registration_id,
                    "native_unverified_peer")
            require(notice in connect.execute(root, "resume", proof)["pending"],
                    "native_missing_notice")
            self._verify(expected["data_ref"])
            outcome = self.gate.execute(run_id, acknowledge)
            require(outcome["state"] == "verified", "native_receipt_unknown")
            return dict(status="acknowledged", launch_authorized=False)

        def accept(value):
            require(type(value) is str and value.isascii() and len(value) == 64
                    and hmac.compare_digest(value, notice), "native_wrong_notice")
            with self.intake.lease():
                return receive()

        return accept
