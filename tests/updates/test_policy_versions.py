import pytest

from trace_core.updates.domain import UpdateChannel
from trace_core.updates.policy import _parse_version, is_installable, is_update_available


def test_version_ordering():
    assert _parse_version("1.10.0") > _parse_version("1.9.0")
    assert _parse_version("1.4.0a1") < _parse_version("1.4.0")
    assert _parse_version("1.5.0-beta.1") < _parse_version("1.5.0")
    with pytest.raises(ValueError, match="invalid version"):
        _parse_version("not-a-version")


def test_availability(signed_release):
    manifest, _, _, _ = signed_release(version="1.5.0")
    assert is_update_available("0.1.0", manifest) is True
    assert is_update_available("1.5.0", manifest) is False
    assert is_update_available("9.9.9", manifest) is False


def test_beta_blocked_on_stable(signed_release):
    manifest, _, _, _ = signed_release(channel="beta")
    verdict = is_installable("0.1.0", manifest, "stable")
    assert verdict.ok is False
    assert verdict.reason


def test_minimum_supported_version(signed_release):
    manifest, _, _, _ = signed_release(minimum_supported_version="1.4.0")
    assert is_installable("0.1.0", manifest, "stable").ok is False
    assert is_installable("1.4.0", manifest, "stable").ok is True


def test_forensic_active_defers(signed_release):
    manifest, _, _, _ = signed_release()
    verdict = is_installable("0.1.0", manifest, "stable", forensic_active=True)
    assert verdict.ok is False
    assert verdict.reason is not None
    assert "forensic" in verdict.reason


def test_channels_are_enum():
    assert UpdateChannel.STABLE == "stable"
    assert UpdateChannel.BETA == "beta"
    assert "nightly" not in [c.value for c in UpdateChannel]
