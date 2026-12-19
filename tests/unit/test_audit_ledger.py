"""Tribunal tests for Subpart-2 tamper-evident audit ledger."""

import hashlib
import json
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest
import sqlalchemy
import sqlalchemy.exc
from sqlalchemy.engine import Connection

from trace_core.audit.domain import GENESIS_CHAIN, AuditAction, chain_hash
from trace_core.audit.dto import AuditFilterDto
from trace_core.audit.models import AuditEventModel
from trace_core.audit.repository import SqlAlchemyAuditRepository, _model_to_dto
from trace_core.audit.service import AuditService
from trace_core.cases.dto import CaseCreateDto
from trace_core.cases.service import CaseService
from trace_core.core.canonical import canonical_json
from trace_core.core.database.migrations import _install_sqlite_audit_triggers, apply_migrations
from trace_core.core.database.session import DatabaseSessionManager

pytestmark = pytest.mark.unit


def test_chain_hash_refuses_inputs_that_are_not_sha256_hex() -> None:
    """The concatenation is only unambiguous when both hashes are exactly 64 chars."""
    from trace_core.core.domain import InvariantViolationError

    digest = "a" * 64
    with pytest.raises(InvariantViolationError):
        chain_hash("a" * 63, digest, 1)
    with pytest.raises(InvariantViolationError):
        chain_hash(digest, "b" * 65, 1)
    assert chain_hash(digest, digest, 1)


def test_clean_chain_verify(session_manager: DatabaseSessionManager) -> None:
    svc = CaseService(session_manager)
    svc.create_case(CaseCreateDto(title="A", lead_examiner="Ex A"))
    svc.create_case(CaseCreateDto(title="B", lead_examiner="Ex B"))
    audit = AuditService(session_manager)
    res = audit.verify()
    assert res.is_valid is True
    assert res.events_verified == 2
    assert res.first_mismatch_seq is None


def _disable_audit_triggers(conn) -> None:  # type: ignore[no-untyped-def]
    for ddl in ("DROP TRIGGER IF EXISTS audit_events_no_update", "DROP TRIGGER IF EXISTS audit_events_no_delete"):
        try:
            conn.execute(sqlalchemy.text(ddl))
        except Exception:
            pass


def _enable_audit_triggers(conn) -> None:  # type: ignore[no-untyped-def]
    for ddl in (
        "CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
        "CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
    ):
        try:
            conn.execute(sqlalchemy.text(ddl))
        except Exception:
            pass


def _tamper_seq_one(session_manager: DatabaseSessionManager) -> None:
    """Break the chain hash of seq 1 behind the append-only triggers.

    One invocation, so a failure points at the tamper and not at a neighbour in the same
    `pytest.raises` block that could also throw.
    """
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET chain_hash=:h WHERE seq=1"), {"h": "f" * 64})
        _enable_audit_triggers(conn)


def _restamp_payload_leaving_signature_stale(session_manager: DatabaseSessionManager) -> None:
    """Edit seq 1's payload and restamp payload_hash and chain_hash to match.

    Every structural link is recomputed, so the only stale field left is the signature.
    That isolates the signature check from the hash chain, which is the only way to reach it:
    a verifier stops at the first mismatch, and the hash links are checked first.
    """
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        row = conn.execute(
            sqlalchemy.text("SELECT payload_json, prev_chain, seq FROM audit_events WHERE seq=1")
        ).fetchone()
        assert row is not None
        obj = json.loads(row[0])
        obj["details"]["title"] = "HACKED"
        new_json = canonical_json(obj).decode("utf-8")
        new_hash = hashlib.sha256(canonical_json(obj)).hexdigest()
        new_chain = chain_hash(row[1], new_hash, row[2])
        conn.execute(
            sqlalchemy.text("UPDATE audit_events SET payload_json=:j, payload_hash=:h, chain_hash=:c WHERE seq=1"),
            {"j": new_json, "h": new_hash, "c": new_chain},
        )
        _enable_audit_triggers(conn)


def test_mutate_payload_json_detected(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(
            sqlalchemy.text("UPDATE audit_events SET payload_json=REPLACE(payload_json, 'T1', 'HACKED') WHERE seq=1")
        )
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "payload_hash"
    assert res.first_mismatch_seq == 1


def test_mutate_payload_and_hash_still_chain_fails(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    CaseService(session_manager).create_case(CaseCreateDto(title="T2", lead_examiner="Ex"))
    _restamp_payload_leaving_signature_stale(session_manager)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.first_mismatch_seq == 1
    assert res.mismatch_type == "signature"


def test_default_key_reports_a_key_problem_not_tampering(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong key must not be reported as an attack, but it must never read as valid.

    Running outside the project directory loses `.env`, so the shipped placeholder key is
    active and every signature recomputes to a different value. That is a key problem, and
    the old wording told the operator to restore from backup.
    """
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    _restamp_payload_leaving_signature_stale(session_manager)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    res = AuditService(session_manager).verify()
    assert res.is_valid is False, "a key problem must never be reported as a valid ledger"
    assert res.mismatch_type == "signing_key"


def test_default_key_still_reports_real_content_tampering_as_tampering(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key diagnostic must not mask an actual edit to the record.

    payload_hash is computed independently of the signing key, so edited content is still
    caught with the placeholder active. This is the test that stops the diagnostic from
    becoming a downgrade.
    """
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET payload_json=:j WHERE seq=1"), {"j": '{"a":1}'})
        _enable_audit_triggers(conn)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "payload_hash", "an edited payload must never be excused as a key problem"


def test_real_key_signature_tampering_is_still_reported_as_a_signature(
    session_manager: DatabaseSessionManager,
) -> None:
    """With the ledger's own key active, a stale signature stays a signature finding."""
    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    CaseService(session_manager).create_case(CaseCreateDto(title="T2", lead_examiner="Ex"))
    _restamp_payload_leaving_signature_stale(session_manager)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "signature"


def test_the_key_problem_says_set_the_key_and_not_restore_from_backup() -> None:
    """The remedy is the whole point: a phantom incident must not send an operator to restore."""
    from trace_core.audit.dto import VerifyResultDto
    from trace_core.audit.renderers import render_verify_result
    from trace_core.core.ui.renderers import console

    with console.capture() as capture:
        render_verify_result(
            VerifyResultDto(is_valid=False, events_verified=0, first_mismatch_seq=1, mismatch_type="signing_key")
        )
    out = capture.get()
    assert "SIGNING KEY UNAVAILABLE" in out
    assert "TAMPER DETECTED" not in out
    assert "Restore audit_events from backup" not in out
    assert "TRACE_SECRET_KEY" in out


def test_a_key_problem_does_not_also_report_tampering(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two cards used to print opposite conclusions, the destructive one last.

    The renderer said "NOT evidence of tampering... do not restore from backup", then
    `do_verify` raised `AuditTamperError` and the error card said "Tamper detected...
    restore from backup" directly beneath it.
    """
    from trace_core.audit.helpers import do_verify
    from trace_core.core.errors import ApplicationError, AuditTamperError
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    _restamp_payload_leaving_signature_stale(session_manager)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    audit_svc = AuditService(session_manager)
    with pytest.raises(ApplicationError) as exc:
        do_verify(audit_svc, "json", None)
    assert not isinstance(exc.value, AuditTamperError)
    assert "tamper" not in str(exc.value).lower()
    assert "restore" not in str(exc.value).lower()


def test_real_tampering_still_reports_tampering(session_manager: DatabaseSessionManager) -> None:
    """The narrowing must not weaken the genuine case."""
    from trace_core.audit.helpers import do_verify
    from trace_core.core.errors import AuditTamperError

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    CaseService(session_manager).create_case(CaseCreateDto(title="T2", lead_examiner="Ex"))
    _tamper_seq_one(session_manager)
    audit_svc = AuditService(session_manager)
    with pytest.raises(AuditTamperError, match="Tamper detected at seq 1"):
        do_verify(audit_svc, "json", None)


def test_the_tamper_remedy_names_key_rotation_not_only_a_restore(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rotating TRACE_SECRET_KEY reads as signature tampering; restoring cannot fix that."""
    import typer

    from trace_core.core.cli.error_handler import capture_cli_errors
    from trace_core.core.errors import AuditTamperError

    with pytest.raises(typer.Exit), capture_cli_errors("Audit Verify"):
        raise AuditTamperError("signature mismatch")
    out = capsys.readouterr().out
    assert "TRACE_SECRET_KEY" in out, out


def test_mutate_chain_hash_detected(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET chain_hash=:h WHERE seq=1"), {"h": "f" * 64})
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "chain_hash"


def test_the_shared_verify_core_refuses_a_tampered_chain(
    session_manager: DatabaseSessionManager,
) -> None:
    """`do_verify` owns the Tamper policy, so no surface can report a broken chain as valid."""
    from trace_core.audit.helpers import do_verify
    from trace_core.core.errors import AuditTamperError

    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    CaseService(session_manager).create_case(CaseCreateDto(title="B", lead_examiner="Ex"))
    audit_svc = AuditService(session_manager)
    assert do_verify(audit_svc, "json", None).is_valid is True
    _tamper_seq_one(session_manager)
    with pytest.raises(AuditTamperError, match="Tamper detected at seq 1"):
        do_verify(audit_svc, "json", None)


def test_the_repl_verify_surface_refuses_a_tampered_chain(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trace_core.audit.shell_handler import AuditShellCommandHandler
    from trace_core.core.cli.registry import ShellContext

    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    CaseService(session_manager).create_case(CaseCreateDto(title="B", lead_examiner="Ex"))
    _tamper_seq_one(session_manager)

    monkeypatch.setattr("trace_core.core.service.db_manager", session_manager)
    rendered: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        "trace_core.core.cli.error_handler.render_error_card",
        lambda title, message, remediation=None: rendered.append((title, message, remediation)),
    )
    assert AuditShellCommandHandler().execute("verify", [], ShellContext()) is True
    assert [title for title, _, _ in rendered] == ["Audit Verify"], rendered
    assert "Tamper detected" in rendered[0][1]


def test_mutate_prev_chain_detected(session_manager: DatabaseSessionManager) -> None:
    for t in ("A", "B"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET prev_chain=:h WHERE seq=2"), {"h": "0" * 64})
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "prev_chain"


def test_delete_middle_row_detected(session_manager: DatabaseSessionManager) -> None:
    for t in ("A", "B", "C"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("DELETE FROM audit_events WHERE seq=2"))
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.first_mismatch_seq == 3


def test_tail_deletion_is_detected_by_the_chain_head_binding(session_manager: DatabaseSessionManager) -> None:
    for t in ("A", "B", "C"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("DELETE FROM audit_events WHERE seq=3"))
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "chain_state"
    assert res.first_mismatch_seq == 3


def test_the_chain_head_cannot_be_deleted_or_rolled_back(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        delete_head = sqlalchemy.text("DELETE FROM audit_chain_state")
        rollback_head = sqlalchemy.text("UPDATE audit_chain_state SET last_seq = last_seq - 1")
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(delete_head)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            conn.execute(rollback_head)
        conn.execute(sqlalchemy.text("UPDATE audit_chain_state SET last_seq = last_seq + 1"))


def test_an_append_signs_the_chain_head_tip(session_manager: DatabaseSessionManager) -> None:
    from trace_core.audit.models import AuditChainStateModel
    from trace_core.audit.signing import verify_bytes

    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.session() as session:
        head = session.get(AuditChainStateModel, 1)
        assert head is not None
        assert head.tip_key_id
        assert head.tip_signature
        message = canonical_json({"last_seq": head.last_seq, "last_chain": head.last_chain_hash})
        assert verify_bytes(head.tip_key_id, message, head.tip_signature)
        moved = canonical_json({"last_seq": head.last_seq + 1, "last_chain": head.last_chain_hash})
        assert not verify_bytes(head.tip_key_id, moved, head.tip_signature)


def test_a_rewritten_head_is_caught_by_the_tail_binding(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        conn.execute(sqlalchemy.text("UPDATE audit_chain_state SET last_chain_hash = :h"), {"h": "f" * 64})
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "chain_state"
    assert res.first_mismatch_seq == 1


def test_a_truncated_tail_with_a_matching_head_is_caught_by_the_signed_tip(
    session_manager: DatabaseSessionManager,
) -> None:
    for t in ("A", "B", "C"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        _disable_chain_state_triggers(conn)
        tail = conn.execute(sqlalchemy.text("SELECT chain_hash FROM audit_events WHERE seq = 2")).scalar()
        conn.execute(sqlalchemy.text("DELETE FROM audit_events WHERE seq = 3"))
        conn.execute(sqlalchemy.text("UPDATE audit_chain_state SET last_seq = 2, last_chain_hash = :h"), {"h": tail})
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "tip_signature"
    assert res.first_mismatch_seq == 2


def test_a_head_that_predates_the_signed_tip_still_verifies(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        conn.execute(sqlalchemy.text("UPDATE audit_chain_state SET tip_key_id = NULL, tip_signature = NULL"))
    res = AuditService(session_manager).verify()
    assert res.is_valid is True


def test_a_head_trailing_the_ledger_is_caught_even_without_the_tip(
    session_manager: DatabaseSessionManager,
) -> None:
    for t in ("A", "B"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_chain_state_triggers(conn)
        first = conn.execute(sqlalchemy.text("SELECT chain_hash FROM audit_events WHERE seq = 1")).scalar()
        conn.execute(
            sqlalchemy.text(
                "UPDATE audit_chain_state SET last_seq = 1, last_chain_hash = :h, "
                "tip_key_id = NULL, tip_signature = NULL"
            ),
            {"h": first},
        )
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "chain_state"
    assert res.first_mismatch_seq == 2


def test_export_refuses_a_ledger_whose_head_does_not_match_the_tail(
    tmp_path, session_manager: DatabaseSessionManager
) -> None:
    from trace_core.core.errors import AuditTamperError

    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        conn.execute(sqlalchemy.text("UPDATE audit_chain_state SET last_chain_hash = :h"), {"h": "f" * 64})
    out = tmp_path / "bundle.jsonl"
    audit_svc = AuditService(session_manager)
    with pytest.raises(AuditTamperError, match="chain_state"):
        audit_svc.export(out)
    assert not out.exists()


def test_rollback_gap_is_warning_not_tamper(session_manager: DatabaseSessionManager) -> None:
    # manually craft gap 1,3
    CaseService(session_manager).create_case(CaseCreateDto(title="A", lead_examiner="Ex"))
    with session_manager.session() as s:
        # insert seq 3 manually with prev = chain of seq1
        m1 = s.scalars(sqlalchemy.select(AuditEventModel).where(AuditEventModel.seq == 1)).first()
        assert m1 is not None
        payload = {
            "action": "CASE_CREATED",
            "actor": "Ex",
            "subject_case_number": "GAP-1",
            "ts": "2026-01-01T00:00:00Z",
            "spec": "trace-audit-v1",
            "canonicalization": "trace-canonical-json-v1",
            "hash_algo": "SHA-256",
            "details": {},
        }
        p_bytes = canonical_json(payload)
        p_hash = hashlib.sha256(p_bytes).hexdigest()
        c_hash = chain_hash(m1.chain_hash, p_hash, 3)
        m3 = AuditEventModel(
            seq=3,
            ts=datetime(2026, 1, 1, tzinfo=UTC),
            action="CASE_CREATED",
            actor="Ex",
            subject_case_number="GAP-1",
            subject_case_id=None,
            payload_json=p_bytes.decode("utf-8"),
            payload_hash=p_hash,
            prev_chain=m1.chain_hash,
            chain_hash=c_hash,
        )
        s.add(m3)
        # update head to 3
        from trace_core.audit.models import AuditChainStateModel
        from trace_core.audit.signing import sign_bytes

        head = s.get(AuditChainStateModel, 1)
        assert head is not None
        head.last_seq = 3
        head.last_chain_hash = c_hash
        head.tip_key_id, head.tip_signature = sign_bytes(canonical_json({"last_seq": 3, "last_chain": c_hash}))
        s.commit()
    res = AuditService(session_manager).verify()
    assert res.is_valid is True
    assert 2 in res.sequence_gaps


def test_audit_failure_rolls_back_case(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = CaseService(session_manager)

    def failing_append(*_a: object, **_kw: object):  # type: ignore[no-untyped-def]
        raise RuntimeError("audit write failed")

    with monkeypatch.context() as mp:
        mp.setattr(SqlAlchemyAuditRepository, "append", failing_append)
        failing_dto = CaseCreateDto(title="Fail", lead_examiner="Ex")
        with pytest.raises(RuntimeError, match="audit write failed"):
            svc.create_case(failing_dto)
        assert len(svc.list_cases()) == 0
        assert AuditService(session_manager).verify().events_verified == 0
    created = svc.create_case(CaseCreateDto(title="OK", lead_examiner="Ex"))
    assert created.title == "OK"


def _attempt_ledger_write(s, stmt: str) -> None:  # type: ignore[no-untyped-def]
    """Execute a tamper statement and commit. Single throwing call for narrow raises blocks."""
    s.execute(sqlalchemy.text(stmt))
    s.commit()


def test_triggers_reject_update_delete(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="T", lead_examiner="Ex"))
    with session_manager.session() as s:
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _attempt_ledger_write(s, "UPDATE audit_events SET actor='hax' WHERE seq=1")
        s.rollback()
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _attempt_ledger_write(s, "DELETE FROM audit_events WHERE seq=1")


def test_export_verifiable_offline(tmp_path, session_manager: DatabaseSessionManager) -> None:  # type: ignore[no-untyped-def]
    for t in ("A", "B"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    out = tmp_path / "bundle.jsonl"
    AuditService(session_manager).export(out)
    assert out.exists()
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3  # header + 2 events
    header = json.loads(lines[0])
    assert header["spec"] == "trace-audit-v1"
    # offline verify: recompute chain from exported file
    prev = GENESIS_CHAIN
    for line in lines[1:]:
        rec = json.loads(line)
        p_hash = hashlib.sha256(rec["payload_json"].encode("utf-8")).hexdigest()
        assert p_hash == rec["payload_hash"]
        exp_chain = chain_hash(rec["prev_chain"], p_hash, rec["seq"])
        assert exp_chain == rec["chain_hash"]
        assert rec["prev_chain"] == prev
        prev = rec["chain_hash"]


def test_canonical_key_order() -> None:
    a = {"z": 1, "a": {"d": 4, "b": 2}}
    b = {"a": {"b": 2, "d": 4}, "z": 1}
    assert canonical_json(a) == canonical_json(b)


def test_non_finite_rejected() -> None:
    nan_payload = {"v": float("nan")}
    with pytest.raises(ValueError, match="Non-finite float"):
        canonical_json(nan_payload)
    inf_payload = {"v": float("inf")}
    with pytest.raises(ValueError, match="Non-finite float"):
        canonical_json(inf_payload)


def test_append_retries_transient_head_collision(session_manager, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A transient seq/head conflict retries on a savepoint instead of failing the case write."""
    from sqlalchemy.exc import IntegrityError

    from trace_core.audit.domain import AuditAction

    calls = {"n": 0}
    orig = SqlAlchemyAuditRepository._append_locked

    def flaky(self, *a, **k):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] < 3:
            raise IntegrityError("INSERT", {}, Exception("collision"))
        return orig(self, *a, **k)

    monkeypatch.setattr(SqlAlchemyAuditRepository, "_append_locked", flaky)
    with session_manager.session() as s:
        dto = SqlAlchemyAuditRepository(s).append(
            AuditAction.CASE_CREATED, "Ex", "2026-CR-0001", None, {}, subject_type="case"
        )
    assert dto.seq == 1
    assert calls["n"] == 3


def test_verify_gaps_capped() -> None:
    """An absurd seq jump is recorded bounded, valid, and never OOMs the detector."""
    from trace_core.audit.domain import AuditAction, build_payload, payload_hash
    from trace_core.audit.verifier import _MAX_GAPS, verify_rows
    from trace_core.core.canonical import canonical_json_str
    from trace_core.core.clock import now_utc

    def _row(seq, prev):  # type: ignore[no-untyped-def]
        ts = now_utc()
        payload = build_payload(AuditAction.CASE_CREATED, "2026-CR-0001", "Ex", {}, ts)
        body = canonical_json_str(payload)
        hashed = payload_hash(payload)
        chained = chain_hash(prev, hashed, seq)
        return AuditEventModel(
            seq=seq,
            ts=ts,
            action="CASE_CREATED",
            actor="Ex",
            subject_case_number="2026-CR-0001",
            payload_json=body,
            payload_hash=hashed,
            prev_chain=prev,
            chain_hash=chained,
        )

    first = _row(1, GENESIS_CHAIN)
    jumped = _row(10**12, first.chain_hash)
    res = verify_rows([first, jumped])
    assert res.is_valid is True
    assert len(res.sequence_gaps) <= _MAX_GAPS


def test_export_header_carries_tip(tmp_path, session_manager: DatabaseSessionManager) -> None:
    """Bundle header names the tip so tail truncation is checkable without an anchor."""
    CaseService(session_manager).create_case(CaseCreateDto(title="T", lead_examiner="Ex"))
    out = tmp_path / "tip.jsonl"
    AuditService(session_manager).export(out)
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    header, last = json.loads(lines[0]), json.loads(lines[-1])
    assert header["last_seq"] == 1
    assert header["last_chain"] == last["chain_hash"]


_EXPORT_RECORD_KEYS = [
    "seq",
    "ts",
    "action",
    "actor",
    "subject_case_number",
    "subject_case_id",
    "subject_device_serial",
    "payload_json",
    "payload_hash",
    "prev_chain",
    "chain_hash",
    "key_id",
    "signature",
]


def _exported_records(out) -> list[dict]:  # type: ignore[no-untyped-def]
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines[1:]]


def test_export_record_key_order_is_pinned(tmp_path, session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="Order", lead_examiner="Ex"))
    out = tmp_path / "order.jsonl"
    AuditService(session_manager).export(out)
    assert list(_exported_records(out)[0].keys()) == _EXPORT_RECORD_KEYS


def test_export_omits_subject_type_by_design(tmp_path, session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="NoSubj", lead_examiner="Ex"))
    with session_manager.session() as s:
        SqlAlchemyAuditRepository(s).append(
            AuditAction.DEVICE_INSPECTED, "Ex", None, None, {"device": "USB-1"}, subject_type="device"
        )
    out = tmp_path / "nosubj.jsonl"
    AuditService(session_manager).export(out)
    records = _exported_records(out)
    assert all("subject_type" not in r for r in records)
    with session_manager.session() as s:
        dto = SqlAlchemyAuditRepository(s).list_events(AuditFilterDto(limit=10))
    assert all(e.subject_type in {"case", "device"} for e in dto)


def test_export_record_line_is_byte_for_byte_stable(tmp_path, session_manager: DatabaseSessionManager, as_user) -> None:
    as_user("clerk")
    CaseService(session_manager).create_case(CaseCreateDto(title="Bytes", lead_examiner="Ex"))
    out = tmp_path / "bytes.jsonl"
    AuditService(session_manager).export(out)
    raw = out.read_bytes()
    line = raw.split(b"\n")[1]
    assert line.startswith(b'{"seq": 1, "ts": "')
    assert b'", "action": "CASE_CREATED", "actor": "clerk@workstation", "subject_case_number": "2026-CR-0001"' in line
    assert b'"subject_device_serial": null, "payload_json": "{\\"action\\":\\"CASE_CREATED\\"' in line
    assert line.endswith(b"}")
    assert b'"key_id": "hmac-v1", "signature": "' in line
    assert raw.endswith(b"\n")


def test_export_reads_the_ledger_rows_once(tmp_path, session_manager: DatabaseSessionManager) -> None:
    from sqlalchemy import event

    CaseService(session_manager).create_case(CaseCreateDto(title="Once", lead_examiner="Ex"))
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        text = " ".join(statement.split()).upper()
        if text.startswith("SELECT") and "FROM AUDIT_EVENTS" in text:
            statements.append(text)

    event.listen(session_manager.engine, "before_cursor_execute", count)
    try:
        AuditService(session_manager).export(tmp_path / "once.jsonl")
    finally:
        event.remove(session_manager.engine, "before_cursor_execute", count)

    assert len([text for text in statements if " WHERE " not in text]) == 1, statements


def test_export_handles_all_nullable_fields_null(tmp_path, session_manager: DatabaseSessionManager) -> None:
    with session_manager.session() as s:
        SqlAlchemyAuditRepository(s).append(
            AuditAction.DEVICE_INSPECTED, "Ex", None, None, {"device": "USB-2"}, subject_type="device"
        )
    out = tmp_path / "nulls.jsonl"
    AuditService(session_manager).export(out)
    record = _exported_records(out)[0]
    assert record["subject_case_number"] is None
    assert record["subject_case_id"] is None
    assert record["subject_device_serial"] is None
    assert list(record.keys()) == _EXPORT_RECORD_KEYS


def test_dto_and_export_disagree_only_on_the_three_documented_fields(
    tmp_path, session_manager: DatabaseSessionManager
) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="Diverge", lead_examiner="Ex"))
    out = tmp_path / "diverge.jsonl"
    AuditService(session_manager).export(out)
    exported = _exported_records(out)[0]
    with session_manager.session() as s:
        model = s.get(AuditEventModel, 1)
        assert model is not None
        dto = _model_to_dto(model)
    assert isinstance(dto.ts, datetime)
    assert dto.ts.tzinfo is not None
    assert isinstance(exported["ts"], str)
    assert exported["ts"].endswith("Z")
    assert dto.action is AuditAction.CASE_CREATED
    assert exported["action"] == "CASE_CREATED"
    assert isinstance(dto.subject_case_id, UUID)
    assert exported["subject_case_id"] == str(dto.subject_case_id)
    assert set(dto.model_dump()) - set(exported) == {"subject_type"}


def _sqlite_trigger_names(session_manager: DatabaseSessionManager) -> set[str]:
    with session_manager.engine.connect() as c:
        rows = c.execute(
            sqlalchemy.text("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_events'")
        ).fetchall()
    return {r[0] for r in rows}


def test_a_restored_database_regains_append_only_protection_on_startup(
    session_manager: DatabaseSessionManager,
) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="Restore", lead_examiner="Ex"))
    assert _sqlite_trigger_names(session_manager) == {"audit_events_no_update", "audit_events_no_delete"}

    with session_manager.engine.begin() as c:
        _disable_audit_triggers(c)
    assert _sqlite_trigger_names(session_manager) == set()
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        _tamper_update(session_manager)

    apply_migrations(session_manager.engine)

    assert _sqlite_trigger_names(session_manager) == {"audit_events_no_update", "audit_events_no_delete"}
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        _tamper_update(session_manager)


def test_reasserting_protection_leaves_a_healthy_database_alone(session_manager: DatabaseSessionManager) -> None:
    from trace_core.core.database.migrations import _reassert_audit_protection

    CaseService(session_manager).create_case(CaseCreateDto(title="Healthy", lead_examiner="Ex"))
    with session_manager.session() as s:
        before = s.execute(sqlalchemy.text("SELECT count(*) FROM audit_events")).scalar()

    _reassert_audit_protection(session_manager.engine)

    with session_manager.session() as s:
        assert s.execute(sqlalchemy.text("SELECT count(*) FROM audit_events")).scalar() == before


def _tamper_update(session_manager: DatabaseSessionManager) -> None:
    with session_manager.session() as s:
        s.execute(sqlalchemy.text("UPDATE audit_events SET actor='tampered' WHERE seq=1"))


def test_installing_the_sqlite_triggers_raises_when_one_cannot_be_created(
    session_manager: DatabaseSessionManager,
) -> None:
    class _FailThird:
        def __init__(self, inner: object) -> None:
            self._inner = inner
            self.dialect = inner.dialect  # type: ignore[attr-defined]
            self._n = 0

        def execute(self, *a: object, **k: object):  # type: ignore[no-untyped-def]
            self._n += 1
            if self._n == 3:
                raise sqlalchemy.exc.OperationalError("CREATE TRIGGER", {}, Exception("disk full"))
            return self._inner.execute(*a, **k)  # type: ignore[attr-defined]

    with session_manager.engine.connect() as c:
        failing = cast(Connection, _FailThird(c))
        with pytest.raises(sqlalchemy.exc.OperationalError):
            _install_sqlite_audit_triggers(failing)


def _resign_seq_one_with_default_key(session_manager: DatabaseSessionManager) -> None:
    """Store a signature that recomputes under the published placeholder.

    This is the state a dev install produced before the refusal existed: a full HMAC
    envelope over the untouched payload, verifiable by anyone holding the repo.
    """
    import hmac

    from trace_core.core.settings import DEV_SECRET_SENTINEL

    with session_manager.session() as s:
        payload_json = s.scalars(sqlalchemy.select(AuditEventModel.payload_json).where(AuditEventModel.seq == 1)).one()
    signature = hmac.new(DEV_SECRET_SENTINEL.encode("utf-8"), payload_json.encode("utf-8"), hashlib.sha256).hexdigest()
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET signature=:s WHERE seq=1"), {"s": signature})
        _enable_audit_triggers(conn)


def test_a_ledger_signed_with_the_development_key_is_never_valid(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-03: signatures that recompute under the public placeholder authenticate nothing."""
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    _resign_seq_one_with_default_key(session_manager)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "insecure_key"
    assert res.first_mismatch_seq == 1


def test_do_verify_treats_a_public_key_ledger_as_a_key_problem(
    session_manager: DatabaseSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same policy as a missing key: no tamper card, no restore advice, not valid either."""
    from trace_core.audit.helpers import do_verify
    from trace_core.core.errors import ApplicationError, AuditTamperError
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    CaseService(session_manager).create_case(CaseCreateDto(title="T1", lead_examiner="Ex"))
    _resign_seq_one_with_default_key(session_manager)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    audit_svc = AuditService(session_manager)
    with pytest.raises(ApplicationError) as exc:
        do_verify(audit_svc, "json", None)
    assert not isinstance(exc.value, AuditTamperError)
    assert "tamper" not in str(exc.value).lower()
    assert "restore" not in str(exc.value).lower()


def test_a_public_key_ledger_card_names_the_problem_not_a_restore() -> None:
    from trace_core.audit.dto import VerifyResultDto
    from trace_core.audit.renderers import render_verify_result
    from trace_core.core.ui.renderers import console

    with console.capture() as capture:
        render_verify_result(
            VerifyResultDto(is_valid=False, events_verified=0, first_mismatch_seq=1, mismatch_type="insecure_key")
        )
    out = capture.get()
    assert "SIGNED WITH THE DEVELOPMENT KEY" in out
    assert "TAMPER DETECTED" not in out
    assert "Restore audit_events from backup" not in out
    assert "TRACE_SECRET_KEY" in out


CHAIN_STATE_TRIGGERS = {"audit_chain_state_no_delete", "audit_chain_state_no_rollback"}


def _chain_state_trigger_names(session_manager: DatabaseSessionManager) -> set[str]:
    with session_manager.engine.connect() as c:
        rows = c.execute(
            sqlalchemy.text("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='audit_chain_state'")
        ).fetchall()
    return {r[0] for r in rows}


def _disable_chain_state_triggers(conn: Connection) -> None:
    for name in sorted(CHAIN_STATE_TRIGGERS):
        conn.execute(sqlalchemy.text(f"DROP TRIGGER IF EXISTS {name}"))


def _shorten_tail_and_rewind_head(session_manager: DatabaseSessionManager, *, keep_tip: bool) -> None:
    """Simulate a privileged rewrite: triggers disabled, last row deleted, head rolled back."""
    with session_manager.session() as s:
        chain_two = s.scalars(sqlalchemy.select(AuditEventModel.chain_hash).where(AuditEventModel.seq == 2)).one()
    tip_clear = "" if keep_tip else ", tip_key_id = NULL, tip_signature = NULL"
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        _disable_chain_state_triggers(conn)
        conn.execute(sqlalchemy.text("DELETE FROM audit_events WHERE seq = 3"))
        conn.execute(
            sqlalchemy.text(f"UPDATE audit_chain_state SET last_seq = 2, last_chain_hash = :h{tip_clear} WHERE id = 1"),
            {"h": chain_two},
        )


def test_a_privileged_rewrite_that_clears_the_tip_needs_the_anchor(
    session_manager: DatabaseSessionManager,
) -> None:
    """Documented boundary: with triggers disabled and the tip cleared, internal checks
    cannot see the shortened tail - the external anchor is the control for that case."""
    for t in ("A", "B", "C"):
        CaseService(session_manager).create_case(CaseCreateDto(title=t, lead_examiner="Ex"))
    _shorten_tail_and_rewind_head(session_manager, keep_tip=False)
    res = AuditService(session_manager).verify()
    assert res.is_valid is True
    assert res.last_seq == 2


def test_a_second_intent_for_the_same_close_position_is_not_duplicated(
    session_manager: DatabaseSessionManager,
) -> None:
    """H-40: one outbox row per (case_number, seq); a repeat record is a no-op."""
    from trace_core.audit.anchor import record_anchor_intent
    from trace_core.audit.models import AnchorIntentModel

    with session_manager.session() as s:
        record_anchor_intent(s, "2026-UNQ-0001", None, 7, "0" * 64)
        s.commit()

    with session_manager.session() as s:
        record_anchor_intent(s, "2026-UNQ-0001", None, 7, "0" * 64)
        s.commit()

    with session_manager.session() as s:
        rows = s.scalars(sqlalchemy.select(AnchorIntentModel)).all()
    assert [(r.case_number, r.seq) for r in rows] == [("2026-UNQ-0001", 7)]


def test_a_restored_database_regains_chain_state_protection_on_startup(
    session_manager: DatabaseSessionManager,
) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="Restore", lead_examiner="Ex"))
    with session_manager.engine.begin() as c:
        _disable_chain_state_triggers(c)
    assert _chain_state_trigger_names(session_manager) == set()

    apply_migrations(session_manager.engine)

    assert _chain_state_trigger_names(session_manager) == CHAIN_STATE_TRIGGERS
    with session_manager.session() as s:
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            _attempt_ledger_write(s, "DELETE FROM audit_chain_state WHERE id = 1")
        s.rollback()


def test_a_legacy_chain_state_trigger_is_dropped_on_startup(
    session_manager: DatabaseSessionManager,
) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="Legacy", lead_examiner="Ex"))
    with session_manager.engine.begin() as c:
        c.execute(
            sqlalchemy.text(
                "CREATE TRIGGER audit_chain_state_no_update_delete BEFORE UPDATE ON audit_chain_state "
                "BEGIN SELECT RAISE(ABORT, 'audit_chain_state only moves forward'); END"
            )
        )

    def attempt_chain_state_update() -> None:
        with session_manager.engine.begin() as c:
            c.execute(sqlalchemy.text("UPDATE audit_chain_state SET last_seq = last_seq + 1 WHERE id = 1"))

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        attempt_chain_state_update()

    apply_migrations(session_manager.engine)

    assert _chain_state_trigger_names(session_manager) == CHAIN_STATE_TRIGGERS
    CaseService(session_manager).create_case(CaseCreateDto(title="Flows", lead_examiner="Ex"))
    assert AuditService(session_manager).verify().is_valid is True


def test_a_chain_state_card_reads_as_tamper() -> None:
    from trace_core.audit.dto import VerifyResultDto
    from trace_core.audit.renderers import render_verify_result
    from trace_core.core.ui.renderers import console

    with console.capture() as capture:
        render_verify_result(
            VerifyResultDto(
                is_valid=False,
                events_verified=2,
                first_seq=1,
                last_seq=2,
                first_mismatch_seq=2,
                mismatch_type="chain_state",
            )
        )
    out = capture.get()
    assert "TAMPER DETECTED" in out
    assert "chain_state" in out


def test_an_actor_column_edit_is_detected_as_tampering(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="C1", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET actor='Mallory' WHERE seq=1"))
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.first_mismatch_seq == 1
    assert res.mismatch_type == "column:actor"


def test_an_action_column_edit_is_detected_as_tampering(session_manager: DatabaseSessionManager) -> None:
    CaseService(session_manager).create_case(CaseCreateDto(title="C2", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET action='CASE_PURGED' WHERE seq=1"))
        _enable_audit_triggers(conn)
    res = AuditService(session_manager).verify()
    assert res.is_valid is False
    assert res.mismatch_type == "column:action"


def test_a_timestamp_column_edit_is_detected_as_tampering() -> None:
    from trace_core.audit.verifier import _column_mismatch

    row = AuditEventModel(
        seq=1,
        ts=datetime(2030, 1, 1, tzinfo=UTC),
        action="CASE_CREATED",
        actor="Ex",
        payload_json=json.dumps({"action": "CASE_CREATED", "actor": "Ex", "ts": "2026-01-01T00:00:00Z"}),
        payload_hash="0" * 64,
        prev_chain="0" * 64,
        chain_hash="0" * 64,
    )
    assert _column_mismatch(row) == ("column:ts", "2026-01-01T00:00:00Z", "2030-01-01T00:00:00Z")


def test_export_refuses_a_ledger_that_fails_verification(tmp_path, session_manager: DatabaseSessionManager) -> None:
    from trace_core.core.errors import AuditTamperError

    CaseService(session_manager).create_case(CaseCreateDto(title="Refuse", lead_examiner="Ex"))
    with session_manager.engine.begin() as conn:
        _disable_audit_triggers(conn)
        conn.execute(sqlalchemy.text("UPDATE audit_events SET actor='Mallory' WHERE seq=1"))
        _enable_audit_triggers(conn)
    out = tmp_path / "refused.jsonl"
    audit_svc = AuditService(session_manager)
    with pytest.raises(AuditTamperError, match="column:actor"):
        audit_svc.export(out)
    assert not out.exists()


def test_export_header_is_signed_by_the_ledger_key(tmp_path, session_manager: DatabaseSessionManager) -> None:
    from trace_core.audit.signing import verify_bytes

    CaseService(session_manager).create_case(CaseCreateDto(title="Signed", lead_examiner="Ex"))
    out = tmp_path / "signed.jsonl"
    AuditService(session_manager).export(out)
    header = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
    key_id = header.pop("key_id")
    signature = header.pop("signature")
    assert verify_bytes(key_id, canonical_json(header), signature)
    header["last_seq"] = header["last_seq"] + 1
    assert not verify_bytes(key_id, canonical_json(header), signature)


def test_row_key_problem_rides_the_same_vocabulary_as_full_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import hmac
    import json

    from trace_core.audit.domain import GENESIS_CHAIN, chain_hash, payload_hash
    from trace_core.audit.signing import HMAC_KEY_ID
    from trace_core.audit.verifier import row_key_problem
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    payload = {"action": "CASE_CREATED", "actor": "Ex", "ts": "2026-01-01T00:00:00+00:00"}
    payload_json = json.dumps(payload)
    payload_digest = payload_hash(payload)
    chain_digest = chain_hash(GENESIS_CHAIN, payload_digest, 1)
    raw = payload_json.encode("utf-8")

    def _sign(secret: str) -> str:
        return hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    def _classify(signature: str, key_id: str = HMAC_KEY_ID, digest: str = payload_digest) -> str | None:
        return row_key_problem(
            payload_json,
            digest,
            GENESIS_CHAIN,
            chain_digest,
            1,
            signature=signature,
            key_id=key_id,
        )

    operator_signed = _sign(settings.secret_key.get_secret_value())
    assert _classify(operator_signed) is None, "a signature that verifies must classify as no problem"

    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    assert _classify(operator_signed) == "signing_key", (
        "with the placeholder key active, a signature only the previous key can produce is "
        "a key problem — the same verdict full verify reports"
    )
    assert _classify(_sign(DEV_SECRET_SENTINEL)) == "insecure_key"
    assert _classify(_sign("some-other-secret"), digest="f" * 64) is None, (
        "a changed payload must stay a tamper verdict even while the placeholder key is "
        "active; the key story may not mask a content edit"
    )

    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)("trace-test-key-operator"))
    assert _classify(_sign("some-other-secret")) is None, (
        "with the signing key available locally, a mismatching signature is not a key problem"
    )
    unknown = "ed25519:" + "f" * 16
    assert _classify("ab" * 32, key_id=unknown) == f"key:{unknown}", (
        "a signature from a key this host does not hold must be reported as the key being "
        "unavailable, not as a content mismatch"
    )
