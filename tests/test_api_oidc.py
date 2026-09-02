"""Tests for the OIDC login path.

These lean on the cookie and claim checks rather than on a live identity
provider: they are the parts that decide whether an unauthenticated request
becomes an authenticated one, and the parts a mistake would silently widen.
"""

from __future__ import annotations

import time

import pytest

from optimiser.api import oidc


def _settings(**over):
    base = dict(
        issuer="https://idm.example.test/oauth2/openid/solar",
        client_id="solar",
        client_secret="cs",
        redirect_uri="https://solar.example.test/auth/callback",
        required_group="solar-admin@idm.example.test",
        session_secret="s" * 32,
        session_ttl_s=3600,
    )
    base.update(over)
    return oidc.OIDCSettings(**base)


class TestSessionCookie:
    def test_round_trip(self):
        s = _settings()
        token = oidc._sign({"who": "sam", "exp": time.time() + 60}, s.session_secret)
        assert oidc._unsign(token, s.session_secret)["who"] == "sam"

    def test_a_tampered_payload_is_refused(self):
        s = _settings()
        token = oidc._sign({"who": "sam", "exp": time.time() + 60}, s.session_secret)
        body, sig = token.split(".", 1)
        forged = oidc._b64e(b'{"who":"root","exp":9999999999}') + "." + sig
        assert oidc._unsign(forged, s.session_secret) is None

    def test_another_secret_cannot_mint_a_session(self):
        token = oidc._sign({"who": "sam", "exp": time.time() + 60}, "a" * 32)
        assert oidc._unsign(token, "b" * 32) is None

    def test_expiry_is_enforced(self):
        s = _settings()
        token = oidc._sign({"who": "sam", "exp": time.time() - 1}, s.session_secret)
        assert oidc._unsign(token, s.session_secret) is None

    @pytest.mark.parametrize("junk", ["", "nodot", "a.b.c.d", "!!!.???", "."])
    def test_malformed_cookies_never_raise(self, junk):
        # This reads an attacker-controlled header; it must return None
        # rather than 500 the request.
        assert oidc._unsign(junk, "s" * 32) is None


class TestClaimChecks:
    def _claims(self, **over):
        base = {
            "iss": "https://idm.example.test/oauth2/openid/solar",
            "aud": "solar",
            "exp": time.time() + 300,
            "groups": ["solar-admin@idm.example.test"],
            "email": "sam@example.test",
        }
        base.update(over)
        return base

    def test_accepts_a_good_token(self):
        oidc._check_claims(self._claims(), _settings())

    def test_rejects_a_foreign_issuer(self):
        with pytest.raises(oidc.OIDCError, match="issuer"):
            oidc._check_claims(
                self._claims(iss="https://evil.example.test"), _settings()
            )

    def test_rejects_a_token_for_another_client(self):
        with pytest.raises(oidc.OIDCError, match="audience"):
            oidc._check_claims(self._claims(aud="netauto-web"), _settings())

    def test_accepts_audience_as_a_list(self):
        oidc._check_claims(self._claims(aud=["solar", "other"]), _settings())

    def test_rejects_an_expired_token(self):
        with pytest.raises(oidc.OIDCError, match="expired"):
            oidc._check_claims(self._claims(exp=time.time() - 1), _settings())

    def test_rejects_a_user_outside_the_group(self):
        with pytest.raises(oidc.OIDCError, match="not in"):
            oidc._check_claims(
                self._claims(groups=["some-other-group@idm.example.test"]),
                _settings(),
            )

    def test_a_bare_group_name_does_not_match(self):
        # Kanidm emits SPNs. Matching the bare name would grant access to
        # anyone in a same-named group in any other realm.
        with pytest.raises(oidc.OIDCError, match="not in"):
            oidc._check_claims(self._claims(groups=["solar-admin"]), _settings())

    def test_missing_groups_claim_is_refused(self):
        with pytest.raises(oidc.OIDCError, match="not in"):
            oidc._check_claims(self._claims(groups=None), _settings())


class TestSettingsFailClosed:
    class _Cfg:
        oidc_client_secret_env = "TEST_OIDC_SECRET"
        oidc_session_secret_env = "TEST_SESSION_SECRET"
        oidc_issuer = "https://idm.example.test/oauth2/openid/solar"
        oidc_client_id = "solar"
        oidc_redirect_uri = "https://solar.example.test/auth/callback"
        oidc_required_group = "solar-admin@idm.example.test"
        oidc_session_ttl_s = 3600

    def test_missing_client_secret_refuses_to_start(self, monkeypatch):
        monkeypatch.delenv("TEST_OIDC_SECRET", raising=False)
        monkeypatch.setenv("TEST_SESSION_SECRET", "x" * 32)
        with pytest.raises(RuntimeError, match="TEST_OIDC_SECRET"):
            oidc.load_settings(self._Cfg())

    def test_missing_session_secret_refuses_to_start(self, monkeypatch):
        monkeypatch.setenv("TEST_OIDC_SECRET", "cs")
        monkeypatch.delenv("TEST_SESSION_SECRET", raising=False)
        with pytest.raises(RuntimeError, match="TEST_SESSION_SECRET"):
            oidc.load_settings(self._Cfg())

    def test_empty_required_group_refuses_to_start(self, monkeypatch):
        monkeypatch.setenv("TEST_OIDC_SECRET", "cs")
        monkeypatch.setenv("TEST_SESSION_SECRET", "x" * 32)
        cfg = self._Cfg()
        cfg.oidc_required_group = ""
        with pytest.raises(RuntimeError, match="oidc_required_group"):
            oidc.load_settings(cfg)
