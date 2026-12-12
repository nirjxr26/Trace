"""An anchor is the only external witness that records were not deleted.

Two holes let a truncated ledger pass: an empty ledger skipped the tip comparison entirely
(last_seq is None, so `exp_seq > res.last_seq` was False), and a deleted anchored row left
anchored_chain None, which skipped the tail comparison.
"""

import json

import pytest


def _signed(envelope: dict) -> dict:
    from trace_core.audit.signing import sign_bytes
    from trace_core.core.canonical import canonical_json

    key_id, signature = sign_bytes(canonical_json(envelope))
    return {**envelope, "key_id": key_id, "signature": signature}


@pytest.fixture
def svc(session_manager):
    from trace_core.audit.service import AuditService
    from trace_core.cases.dto import CaseCreateDto
    from trace_core.cases.service import CaseService

    CaseService(session_manager).create_case(CaseCreateDto(title="Anchor subject", lead_examiner="Ex"))
    return AuditService(session_manager)


def _verify(svc, envelope: dict, anchor_path) -> None:
    from trace_core.audit.anchor import verify_against_anchor

    anchor_path.write_text(json.dumps(envelope), encoding="utf-8")
    verify_against_anchor(svc, svc.verify(), str(anchor_path))


def test_an_anchor_against_an_empty_ledger_is_a_mismatch_not_a_pass(svc, tmp_path) -> None:
    """`last_seq is None` made `exp_seq > res.last_seq` False, so an emptied ledger
    accepted an anchor naming records it no longer had."""
    from trace_core.audit.anchor import check_anchor_match
    from trace_core.core.errors import AnchorVerificationError

    empty = type(svc.verify())
    res = empty(is_valid=True, events_verified=0)
    envelope = _signed({"last_seq": 9, "last_chain": "a" * 64})
    with pytest.raises(AnchorVerificationError, match="another ledger"):
        check_anchor_match(res, envelope, None)


def test_a_deleted_anchored_row_is_reported_not_skipped(svc, tmp_path) -> None:
    """`get_by_seq` returning None left anchored_chain None, and the tail comparison is
    guarded on it being truthy — so the record the anchor witnessed could vanish silently."""
    from trace_core.audit.anchor import verify_against_anchor
    from trace_core.core.errors import AnchorVerificationError

    envelope = _signed({"last_seq": 5, "last_chain": "b" * 64})
    res = type(svc.verify())(is_valid=True, events_verified=9, first_seq=1, last_seq=9, last_chain="a" * 64)

    class _Svc:
        def get_by_seq(self, _seq):  # type: ignore[no-untyped-def]
            return None

    anchor_path = tmp_path / "anchor.json"
    anchor_path.write_text(json.dumps(envelope), encoding="utf-8")
    missing_row_service = _Svc()
    path_arg = str(anchor_path)
    with pytest.raises(AnchorVerificationError, match="no longer in the ledger"):
        verify_against_anchor(missing_row_service, res, path_arg)


def test_the_verified_scan_carries_the_tip_chain(svc) -> None:  # type: ignore[no-untyped-def]
    seq, chain = svc.head()
    res = svc.verify()
    assert res.last_seq == seq
    assert res.last_chain == chain


def test_the_anchor_tip_uses_the_verified_chain_not_a_fresh_row_read(svc, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from trace_core.audit.anchor import verify_against_anchor

    seq, chain = svc.head()
    anchor_path = tmp_path / "anchor.json"
    anchor_path.write_text(json.dumps(_signed({"last_seq": seq, "last_chain": chain})), encoding="utf-8")

    class _Svc:
        def get_by_seq(self, _seq):  # type: ignore[no-untyped-def]
            raise AssertionError("the tip must come from the verified scan")

    verify_against_anchor(_Svc(), svc.verify(), str(anchor_path))


def test_an_anchor_file_that_is_not_an_object_is_a_readable_error(svc, tmp_path) -> None:
    """Valid JSON that is not a dict reached `.get` and raised AttributeError, which
    `capture_cli_errors` reported as an unexpected operational error."""
    from trace_core.audit.anchor import verify_against_anchor
    from trace_core.core.errors import ValidationError

    anchor_path = tmp_path / "anchor.json"
    anchor_path.write_text("[1, 2, 3]", encoding="utf-8")
    res = svc.verify()
    path_arg = str(anchor_path)
    with pytest.raises(ValidationError, match="not an anchor"):
        verify_against_anchor(svc, res, path_arg)


def test_an_intact_anchor_still_passes(svc, tmp_path) -> None:
    """The three holes above must not have broken the working case."""
    seq, chain = svc.head()
    _verify(svc, _signed({"last_seq": seq, "last_chain": chain}), tmp_path / "anchor.json")


def _signed_with_the_development_key(envelope: dict) -> dict:
    import hashlib
    import hmac

    from trace_core.core.canonical import canonical_json
    from trace_core.core.settings import DEV_SECRET_SENTINEL

    signature = hmac.new(DEV_SECRET_SENTINEL.encode("utf-8"), canonical_json(envelope), hashlib.sha256).hexdigest()
    return {**envelope, "key_id": "hmac-v1", "signature": signature}


def test_an_anchor_signed_with_the_development_key_is_refused(svc, monkeypatch) -> None:
    """F-03: while the public placeholder is active its signatures authenticate nothing, and a
    forged anchor whose reference digest was recomputed would otherwise compare clean."""
    from trace_core.audit.anchor import check_anchor_match
    from trace_core.core.errors import AnchorVerificationError
    from trace_core.core.settings import DEV_SECRET_SENTINEL, settings

    seq, chain = svc.head()
    envelope = _signed_with_the_development_key({"last_seq": seq, "last_chain": chain})
    res = type(svc.verify())(is_valid=True, events_verified=1, first_seq=1, last_seq=seq)
    monkeypatch.setattr(settings, "secret_key", type(settings.secret_key)(DEV_SECRET_SENTINEL))
    with pytest.raises(AnchorVerificationError, match="development key"):
        check_anchor_match(res, envelope, chain)
