from __future__ import annotations

from types import SimpleNamespace

from integrations import local_auth


class _FakeAuth:
    def __init__(self, *, user=None, session=None, error: Exception | None = None):
        self._user = user
        self._session = session
        self._error = error

    def set_session(self, access_token: str, refresh_token: str) -> None:
        if self._error is not None:
            raise self._error

    def get_user(self):
        if self._error is not None:
            raise self._error
        return SimpleNamespace(user=self._user)

    def get_session(self):
        return self._session


class _FakeClient:
    def __init__(self, auth: _FakeAuth):
        self.auth = auth


def _point_session(tmp_path, monkeypatch):
    session_file = tmp_path / "session.json"
    monkeypatch.setattr(local_auth, "SESSION_FILE", session_file)
    return session_file


def test_restore_refuses_to_clobber_switched_account(tmp_path, monkeypatch):
    session_file = _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )
    refreshed = SimpleNamespace(access_token="alice-new-at", refresh_token="alice-new-rt")

    def fake_create():
        # Simulate Bob logging in after Alice's restore already loaded disk.
        local_auth.save_session(
            {
                "user_id": "bob",
                "email": "bob@example.test",
                "access_token": "bob-at",
                "refresh_token": "bob-rt",
            }
        )
        return _FakeClient(_FakeAuth(user=SimpleNamespace(id="alice"), session=refreshed))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["user_id"] == "bob"
    assert disk["access_token"] == "bob-at"
    assert result is not None
    assert result["user_id"] == "bob"
    assert session_file.exists()


def test_restore_refuses_to_resurrect_session_after_logout(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )
    refreshed = SimpleNamespace(access_token="alice-new-at", refresh_token="alice-new-rt")

    def fake_create():
        local_auth.clear_session()
        return _FakeClient(_FakeAuth(user=SimpleNamespace(id="alice"), session=refreshed))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)

    result = local_auth.restore_session()

    assert result is None
    assert local_auth.load_session() is None


def test_restore_updates_tokens_for_same_user(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )
    refreshed = SimpleNamespace(access_token="alice-new-at", refresh_token="alice-new-rt")
    monkeypatch.setattr(
        local_auth,
        "_create_client",
        lambda: _FakeClient(_FakeAuth(user=SimpleNamespace(id="alice"), session=refreshed)),
    )

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert result is not None
    assert result["access_token"] == "alice-new-at"
    assert disk is not None
    assert disk["user_id"] == "alice"
    assert disk["access_token"] == "alice-new-at"
    assert disk["refresh_token"] == "alice-new-rt"


def test_restore_invalid_token_does_not_clear_switched_account(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-stale-at",
            "refresh_token": "alice-stale-rt",
        }
    )

    def fake_create():
        local_auth.save_session(
            {
                "user_id": "bob",
                "email": "bob@example.test",
                "access_token": "bob-at",
                "refresh_token": "bob-rt",
            }
        )
        return _FakeClient(_FakeAuth(error=RuntimeError("token expired")))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["user_id"] == "bob"
    assert disk["access_token"] == "bob-at"
    assert result is not None
    assert result["user_id"] == "bob"


def test_restore_stale_refresh_does_not_clear_rotated_same_user_session(tmp_path, monkeypatch):
    """GoTrue one-time refresh: sibling restore wrote RT2; our stale RT1 must not wipe it."""
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )

    def fake_create():
        local_auth.save_session(
            {
                "user_id": "alice",
                "email": "alice@example.test",
                "access_token": "alice-new-at",
                "refresh_token": "alice-new-rt",
            }
        )
        return _FakeClient(_FakeAuth(error=RuntimeError("Invalid Refresh Token: Already Used")))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["user_id"] == "alice"
    assert disk["access_token"] == "alice-new-at"
    assert disk["refresh_token"] == "alice-new-rt"
    assert result is not None
    assert result["refresh_token"] == "alice-new-rt"


def test_restore_refuses_to_overwrite_rotated_same_user_tokens(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )
    refreshed = SimpleNamespace(access_token="alice-flight-at", refresh_token="alice-flight-rt")

    def fake_create():
        local_auth.save_session(
            {
                "user_id": "alice",
                "email": "alice@example.test",
                "access_token": "alice-newer-at",
                "refresh_token": "alice-newer-rt",
            }
        )
        return _FakeClient(_FakeAuth(user=SimpleNamespace(id="alice"), session=refreshed))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["access_token"] == "alice-newer-at"
    assert disk["refresh_token"] == "alice-newer-rt"
    assert result is not None
    assert result["refresh_token"] == "alice-newer-rt"


def test_restore_timeout_does_not_return_preflight_after_logout(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-at",
            "refresh_token": "alice-rt",
        }
    )

    def fake_create():
        local_auth.clear_session()
        return _FakeClient(_FakeAuth(error=TimeoutError("network timed out during get_user")))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    assert result is None
    assert local_auth.load_session() is None


def test_restore_connection_error_returns_switched_disk_session(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-at",
            "refresh_token": "alice-rt",
        }
    )

    def fake_create():
        local_auth.save_session(
            {
                "user_id": "bob",
                "email": "bob@example.test",
                "access_token": "bob-at",
                "refresh_token": "bob-rt",
            }
        )
        return _FakeClient(_FakeAuth(error=ConnectionError("connection reset by peer")))

    monkeypatch.setattr(local_auth, "_create_client", fake_create)
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["user_id"] == "bob"
    assert result is not None
    assert result["user_id"] == "bob"
    assert result["access_token"] == "bob-at"


def test_restore_timeout_keeps_same_user_when_disk_unchanged(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-at",
            "refresh_token": "alice-rt",
        }
    )
    monkeypatch.setattr(
        local_auth,
        "_create_client",
        lambda: _FakeClient(_FakeAuth(error=TimeoutError("network timed out"))),
    )

    result = local_auth.restore_session()

    assert result is not None
    assert result["user_id"] == "alice"
    assert result["access_token"] == "alice-at"
    disk = local_auth.load_session()
    assert disk is not None
    assert disk["user_id"] == "alice"


def test_restore_persists_rotated_rt_before_get_user_transient_failure(tmp_path, monkeypatch):
    """Expired-AT set_session consumes RT1; get_user timeout must not orphan RT2 on disk."""
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-expired-at",
            "refresh_token": "alice-rt1",
        }
    )
    rotated = SimpleNamespace(access_token="alice-at2", refresh_token="alice-rt2")

    class Auth(_FakeAuth):
        def set_session(self, access_token: str, refresh_token: str):
            assert refresh_token == "alice-rt1"
            self._session = rotated
            return SimpleNamespace(session=rotated)

        def get_user(self):
            raise TimeoutError("timed out on GET /user after refresh")

        def get_session(self):
            return self._session

    monkeypatch.setattr(local_auth, "_create_client", lambda: _FakeClient(Auth()))
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-rt2"
    assert disk["access_token"] == "alice-at2"
    assert result is not None
    assert result["refresh_token"] == "alice-rt2"
    assert result["access_token"] == "alice-at2"


def test_merge_refuses_stale_refresh_when_disk_already_rotated(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-rt2-at",
            "refresh_token": "alice-rt2",
        }
    )

    ok = local_auth.merge_session_tokens_if_same_user(
        "alice",
        access_token="alice-rt1-at",
        refresh_token="alice-rt1",
        expected_refresh_token="alice-rt1",
    )

    assert ok is False
    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-rt2"


def test_merge_updates_when_expected_refresh_still_on_disk(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-rt1-at",
            "refresh_token": "alice-rt1",
        }
    )

    ok = local_auth.merge_session_tokens_if_same_user(
        "alice",
        access_token="alice-rt2-at",
        refresh_token="alice-rt2",
        expected_refresh_token="alice-rt1",
    )

    assert ok is True
    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-rt2"
    assert disk["access_token"] == "alice-rt2-at"


def test_invalid_session_error_ignores_tls_and_invalid_json():
    assert local_auth._invalid_session_error(RuntimeError("Invalid Refresh Token: Already Used"))
    assert local_auth._invalid_session_error(RuntimeError("token expired"))
    assert not local_auth._invalid_session_error(RuntimeError("certificate has expired"))
    assert not local_auth._invalid_session_error(RuntimeError("invalid JSON response from proxy"))


def test_invalid_session_error_ignores_http_500_token_url():
    """AuthUnknownError from gotrue embeds grant_type=refresh_token in the URL."""
    msg = (
        "Server error '500 Internal Server Error' for url "
        "'https://xxx.supabase.co/auth/v1/token?grant_type=refresh_token'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/500"
    )
    assert not local_auth._invalid_session_error(RuntimeError(msg))
    assert local_auth._invalid_session_error(RuntimeError("Invalid Refresh Token: Already Used"))
    assert local_auth._invalid_session_error(RuntimeError("invalid_refresh_token"))


def test_restore_http_500_token_url_does_not_clear_valid_session(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-at",
            "refresh_token": "alice-rt",
        }
    )
    msg = (
        "Server error '500 Internal Server Error' for url "
        "'https://xxx.supabase.co/auth/v1/token?grant_type=refresh_token'"
    )
    monkeypatch.setattr(
        local_auth,
        "_create_client",
        lambda: _FakeClient(_FakeAuth(error=RuntimeError(msg))),
    )
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-rt"
    assert result is not None
    assert result["refresh_token"] == "alice-rt"


def test_restore_tls_expired_does_not_clear_valid_session(tmp_path, monkeypatch):
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-at",
            "refresh_token": "alice-rt",
        }
    )
    monkeypatch.setattr(
        local_auth,
        "_create_client",
        lambda: _FakeClient(_FakeAuth(error=RuntimeError("SSLCertVerificationError: certificate has expired"))),
    )
    monkeypatch.setattr(local_auth, "auto_relogin", lambda: {"user_id": "should-not-run"})

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-rt"
    assert result is not None
    assert result["refresh_token"] == "alice-rt"


def test_restore_get_session_none_returns_rotated_disk_tokens(tmp_path, monkeypatch):
    """Sibling wrote RT2 while get_user succeeded but get_session returned None."""
    _point_session(tmp_path, monkeypatch)
    local_auth.save_session(
        {
            "user_id": "alice",
            "email": "alice@example.test",
            "access_token": "alice-old-at",
            "refresh_token": "alice-old-rt",
        }
    )

    class Auth(_FakeAuth):
        def set_session(self, access_token: str, refresh_token: str) -> None:
            return None

        def get_user(self):
            local_auth.save_session(
                {
                    "user_id": "alice",
                    "email": "alice@example.test",
                    "access_token": "alice-new-at",
                    "refresh_token": "alice-new-rt",
                }
            )
            return SimpleNamespace(user=SimpleNamespace(id="alice"))

        def get_session(self):
            return None

    monkeypatch.setattr(local_auth, "_create_client", lambda: _FakeClient(Auth()))

    result = local_auth.restore_session()

    disk = local_auth.load_session()
    assert disk is not None
    assert disk["refresh_token"] == "alice-new-rt"
    assert result is not None
    assert result["refresh_token"] == "alice-new-rt"
