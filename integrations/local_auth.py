"""Local Supabase auth and model configuration storage."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from integrations.supabase_public_config import SUPABASE_ANON_KEY, SUPABASE_ANON_URL

logger = logging.getLogger(__name__)

SESSION_DIR = Path.home() / ".wyckoff"
SESSION_FILE = SESSION_DIR / "session.json"
CONFIG_FILE = SESSION_DIR / "wyckoff.json"
_OLD_CONFIG_FILE = SESSION_DIR / "config.json"
# Disk marker so an in-flight login() can detect logout / a newer login that
# started while sign-in was on the network (IPC has 4 workers; CLI+desktop share
# ~/.wyckoff). Cleared by logout and by a successful login persist.
_LOGIN_ATTEMPT_ID_KEY = "login_attempt_id"
# Provenance of values pulled from cloud user_settings: owner user_id plus a
# fingerprint per value. Logout / account switch removes only values that still
# match, so hand-entered or later-edited keys stay put.
_CLOUD_SYNCED_KEY = "cloud_synced"
_CONFIG_THREAD_LOCK = threading.RLock()
_SESSION_THREAD_LOCK = threading.RLock()
# Serializes login / logout / auto_relogin credential+session coupling so a
# concurrent auto_relogin cannot observe "session gone, password still present"
# and resurrect a logout, or overwrite a mid-flight account switch.
_AUTH_IDENTITY_LOCK = threading.RLock()


def save_session(data: dict[str, Any]) -> None:
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        _atomic_write_json(SESSION_FILE, data)


def load_session() -> dict[str, Any] | None:
    return _read_session_file()


def login(email: str, password: str) -> dict[str, Any]:
    # Claim this attempt on disk before the network round-trip. logout() and a
    # newer login() replace login_attempt_id; persisting after that would
    # resurrect a logout or clobber the account that won the race (#518 left
    # auto_relogin CAS'd but login() still wrote unconditionally).
    with _AUTH_IDENTITY_LOCK:
        attempt_id = secrets.token_hex(16)
        save_config_key(_LOGIN_ATTEMPT_ID_KEY, attempt_id)
    data = _sign_in_with_password(email, password)
    with _AUTH_IDENTITY_LOCK:
        if not _persist_login_if_attempt_current(attempt_id, email, password, data):
            logger.warning("refusing to persist login: logout or newer login during sign-in")
            raise RuntimeError("登录未完成：期间发生了退出或另一次登录")
    return data


def auto_relogin() -> dict[str, Any] | None:
    with _AUTH_IDENTITY_LOCK:
        email, password = _stored_login_credentials()
    if not email or not password:
        return None
    try:
        data = _sign_in_with_password(email, password)
    except Exception:
        logger.debug("auto re-login failed", exc_info=True)
        return None
    with _AUTH_IDENTITY_LOCK:
        return _persist_auto_relogin_if_unchanged(email, password, data)


def restore_session() -> dict[str, Any] | None:
    data = load_session()
    if not data or not data.get("access_token") or not data.get("refresh_token"):
        return auto_relogin()
    # Capture identity + the refresh token we are about to present before the
    # network round-trip. Desktop IPC overlaps account→restore_session with
    # auth_logout / auth_login on other workers; saving or clearing after
    # logout/switch would resurrect Alice or wipe Bob. Same-user overlap is
    # also real: GoTrue rotates refresh tokens, so a sibling restore that
    # already wrote RT2 must not be cleared when our stale RT1 comes back
    # "already used" — #512 only CAS'd user_id.
    expected_user_id = str(data.get("user_id") or "")
    expected_refresh_token = str(data.get("refresh_token") or "")
    try:
        client = _create_client()
        resp = client.auth.set_session(data["access_token"], data["refresh_token"])
        # Expired-AT set_session refreshes and consumes RT1 server-side. Persist
        # RT2 before get_user: a transient failure there used to return/leave RT1
        # on disk while RT2 lived only in this doomed client — next restore then
        # hit Already Used and cleared a recoverable session.
        session = getattr(resp, "session", None) or client.auth.get_session()
        adopted = _persist_restored_session_tokens(
            data, session, expected_user_id=expected_user_id, expected_refresh_token=expected_refresh_token
        )
        if adopted is None:
            return load_session()
        expected_refresh_token = adopted
        user_resp = client.auth.get_user()
        if not user_resp or not user_resp.user:
            if _clear_session_if_same_user(expected_user_id, expected_refresh_token=expected_refresh_token):
                return auto_relogin()
            return load_session()
        session = client.auth.get_session()
        adopted = _persist_restored_session_tokens(
            data, session, expected_user_id=expected_user_id, expected_refresh_token=expected_refresh_token
        )
        if adopted is None:
            return load_session()
        expected_refresh_token = adopted
        return _restored_session_if_disk_unchanged(
            expected_user_id, data, expected_refresh_token=expected_refresh_token
        )
    except Exception as exc:
        logger.debug("session restore failed", exc_info=True)
        if _invalid_session_error(exc):
            if _clear_session_if_same_user(expected_user_id, expected_refresh_token=expected_refresh_token):
                return auto_relogin()
            return load_session()
        # Transient network errors still must not return the pre-flight principal
        # after logout/switch — #512 only CAS'd disk writes, not this return.
        # Same-user RT rotation: do not hand the caller a stale RT1 while disk has RT2.
        return _restored_session_if_disk_unchanged(
            expected_user_id, data, expected_refresh_token=expected_refresh_token
        )


def logout() -> None:
    """退出登录：清 session **并**清掉自动重登凭据。

    只删 session 文件是不够的：`login()` 会把邮箱和明文密码写进 config 供
    `auto_relogin()` 用，而 `agents/tool_context.py` 在 token 失效时会调它 ——
    于是「退出登录」之后的下一次工具调用会把用户**静默登回去**（实测复现）。

    用户点退出就是要退出。所以这里把凭据一起清掉，即便代价是 CLI / daemon
    在显式退出后也需要重新登录 —— 那比「退了但没退」正确。

    注意 `auto_relogin` 仍然保留：它是 token 过期时的续期路径，不是登录态的
    来源。清掉凭据只让它拿不到东西，不会改变续期逻辑本身。

    云端拉来的密钥也属于这个账号，一并带走：配置是本地优先、只补空缺，留下来的话
    下一个账号既会用到它，自己的云端配置也补不进来。

    顺序：先清凭据（防 auto_relogin 复活），再清 session（让在途 pull 的磁盘
    身份 CAS 失败），最后清云端密钥（扫掉更早写下的残留）。IPC 多 worker 下
    `account`→`restore_session` / 工具 `auto_relogin` 会与 `auth_logout` 并发；
    若 session 先空而密码还在，就会在「已退出」窗口里被静默登回去。
    """
    with _AUTH_IDENTITY_LOCK:
        # 只清登录凭据 —— `last_email` 刻意保留，它不能用来登录，只用于下次预填邮箱。
        # 清 email 和 password 两个而不只是 password：留一个能自动登录的孤立 email
        # 会让「退出」名不副实。
        # Also invalidate in-flight login(): otherwise a slow auth_login worker
        # finishes after logout and writes session.json back.
        for key in ("email", "password", _LOGIN_ATTEMPT_ID_KEY):
            try:
                save_config_key(key, "")
            except OSError:
                logger.warning("failed to clear stored credential: %s", key, exc_info=True)
        clear_session()
        try:
            clear_cloud_synced_config()
        except OSError:
            logger.warning("failed to clear cloud-synced config", exc_info=True)


def clear_session() -> None:
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        try:
            SESSION_FILE.unlink(missing_ok=True)
        except OSError:
            logger.warning("failed to clear session file", exc_info=True)


def merge_session_tokens_if_same_user(
    expected_user_id: str,
    *,
    access_token: str,
    refresh_token: str,
    email: str = "",
    expected_refresh_token: str = "",
) -> bool:
    """Update tokens on disk only when session still matches this tool flight.

    Read-check-write runs under the session lock so MCP/tool refresh cannot
    clobber a concurrent desktop logout or account switch (#507 TOCTOU).

    ``expected_refresh_token`` is the refresh token the caller held before
    ``create_user_client`` / refresh. Matching ``user_id`` alone is not enough:
    GoTrue ``set_session`` with a still-valid access token does **not** refresh,
    so a stale in-memory RT1 would otherwise overwrite a sibling restore's RT2
    and leave disk holding an already-used refresh token (#633 family).
    """
    if not str(expected_user_id or "").strip():
        return False
    if not access_token or not refresh_token:
        return False
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        current = _read_session_file()
        if not _same_session_user(current, expected_user_id):
            return False
        if not _same_session_refresh_token(current, expected_refresh_token):
            return False
        assert current is not None
        current["access_token"] = access_token
        current["refresh_token"] = refresh_token
        if email:
            current["email"] = email
        _atomic_write_json(SESSION_FILE, current)
        return True


def _read_session_file() -> dict[str, Any] | None:
    if not SESSION_FILE.exists():
        return None
    try:
        return json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def _stored_login_credentials() -> tuple[str, str]:
    cfg = load_config()
    email = str(cfg.get("email", "") or "").strip()
    password = str(cfg.get("password", "") or "").strip()
    return email, password


def _sign_in_with_password(email: str, password: str) -> dict[str, Any]:
    client = _create_client()
    resp = client.auth.sign_in_with_password({"email": email, "password": password})
    return {
        "user_id": resp.user.id,
        "email": resp.user.email,
        "access_token": resp.session.access_token,
        "refresh_token": resp.session.refresh_token,
    }


def _persist_auto_relogin_if_unchanged(email: str, password: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Save auto-relogin only when logout/switch did not change identity mid-flight.

    Credential and session checks must run under the session file lock: IPC workers
    are separate processes, so ``_AUTH_IDENTITY_LOCK`` cannot serialize them. A
    check-then-``save_session`` gap lets ``auth_login(Bob)`` land after Alice's
    unlocked observation and get overwritten (Alice tokens + Bob password).
    """
    new_user = str(data.get("user_id") or "")
    if not new_user:
        return None
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        current_email, current_password = _stored_login_credentials()
        if current_email != email or current_password != password:
            logger.warning("refusing to persist auto-relogin: credentials changed during sign-in")
            return None
        disk = _read_session_file()
        if disk is not None and not _same_session_user(disk, new_user):
            logger.warning(
                "refusing to persist auto-relogin: disk user %s != signed-in user %s",
                disk.get("user_id"),
                new_user,
            )
            return None
        _atomic_write_json(SESSION_FILE, data)
        return data


def _login_attempt_still_current(attempt_id: str) -> bool:
    """True when this login() claim still owns the disk marker."""
    expected = str(attempt_id or "").strip()
    if not expected:
        return False
    return str(load_config().get(_LOGIN_ATTEMPT_ID_KEY) or "").strip() == expected


def _persist_login_if_attempt_current(
    attempt_id: str,
    email: str,
    password: str,
    data: dict[str, Any],
) -> bool:
    """Persist login only when this attempt still owns the disk marker.

    Attempt re-check and session/credential writes run under the config + session
    file locks: IPC workers are separate processes, so ``_AUTH_IDENTITY_LOCK``
    cannot serialize them. An unlocked check-then-``save_session`` gap lets a
    finished ``auth_login(Bob)`` / ``logout`` land after Alice's observation and
    get overwritten (Bob clobbered / logout resurrection).
    """
    expected = str(attempt_id or "").strip()
    if not expected:
        return False
    # Config then session — same order as logout's credential clear → session
    # clear — so cross-process login/logout cannot ABBA-deadlock on the flocks.
    with _write_lock(CONFIG_FILE, _CONFIG_THREAD_LOCK):
        cfg = _ensure_models_format(_load_config_for_update())
        if str(cfg.get(_LOGIN_ATTEMPT_ID_KEY) or "").strip() != expected:
            return False
        with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
            _atomic_write_json(SESSION_FILE, data)
        # Keep config lock through credential flip, attempt clear, and cloud purge
        # so another worker cannot observe a half-written identity.
        keep_user_id = str(data.get("user_id") or "")
        cfg["email"] = email
        cfg["password"] = password
        # last_email is convenience-only (not a credential); logout keeps it.
        cfg["last_email"] = email
        cfg[_LOGIN_ATTEMPT_ID_KEY] = ""
        if _CLOUD_SYNCED_KEY in cfg:
            _purge_cloud_synced(cfg, keep_user_id=keep_user_id)
        _atomic_write_json(CONFIG_FILE, cfg, indent=2)
        return True


def _same_session_user(current: dict[str, Any] | None, expected_user_id: str) -> bool:
    if current is None:
        return False
    expected = str(expected_user_id or "")
    if not expected:
        return False
    return str(current.get("user_id") or "") == expected


def _restored_session_if_disk_unchanged(
    expected_user_id: str,
    data: dict[str, Any],
    *,
    expected_refresh_token: str = "",
) -> dict[str, Any] | None:
    """Return in-memory restore result only when disk still matches this flight."""
    disk = load_session()
    if not _same_session_user(disk, expected_user_id):
        logger.warning("refusing to return restored session: disk identity changed during refresh")
        return disk
    if expected_refresh_token and disk is not None:
        disk_rt = str(disk.get("refresh_token") or "")
        data_rt = str(data.get("refresh_token") or "")
        # Allow pre-flight RT (no rotation yet) or the tokens we just wrote/hold.
        # A sibling's newer RT must win — do not return stale RT1 to sync/IPC.
        if disk_rt and disk_rt not in {expected_refresh_token, data_rt}:
            logger.warning("refusing to return restored session: disk refresh rotated during refresh")
            return disk
    return data


def _persist_restored_session_tokens(
    data: dict[str, Any],
    session: Any,
    *,
    expected_user_id: str,
    expected_refresh_token: str,
) -> str | None:
    """Copy session tokens into ``data`` and CAS-write; return RT for later CAS.

    ``None`` means disk identity/RT moved — caller should ``return load_session()``.
    """
    if session is None:
        return expected_refresh_token
    new_at = getattr(session, "access_token", None)
    new_rt = getattr(session, "refresh_token", None)
    if not new_at or not new_rt:
        return expected_refresh_token
    data["access_token"] = new_at
    data["refresh_token"] = new_rt
    if not _save_session_if_same_user(
        expected_user_id,
        data,
        expected_refresh_token=expected_refresh_token,
    ):
        logger.warning("refusing to persist restored session: disk identity changed during refresh")
        return None
    return str(new_rt)


def _save_session_if_same_user(
    expected_user_id: str,
    data: dict[str, Any],
    *,
    expected_refresh_token: str = "",
) -> bool:
    """Persist refreshed tokens only when disk still matches the restored flight.

    ``expected_refresh_token`` is the pre-flight disk value. If another same-user
    restore already rotated past it, refuse so we do not clobber the newer tokens.
    """
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        current = _read_session_file()
        if not _same_session_user(current, expected_user_id):
            return False
        if not _same_session_refresh_token(current, expected_refresh_token):
            return False
        _atomic_write_json(SESSION_FILE, data)
        return True


def _clear_session_if_same_user(
    expected_user_id: str,
    *,
    expected_refresh_token: str = "",
) -> bool:
    """Delete session.json only when it still matches the failed restore flight.

    Matching ``user_id`` alone is not enough: a concurrent restore for the same
    user may have already written a rotated refresh token. Clearing on user_id
    would delete that valid session after GoTrue rejects the stale token.
    """
    with _write_lock(SESSION_FILE, _SESSION_THREAD_LOCK):
        current = _read_session_file()
        if not _same_session_user(current, expected_user_id):
            return False
        if not _same_session_refresh_token(current, expected_refresh_token):
            return False
        try:
            SESSION_FILE.unlink(missing_ok=True)
        except OSError:
            logger.warning("failed to clear session file", exc_info=True)
            return False
        return True


def _same_session_refresh_token(current: dict[str, Any] | None, expected_refresh_token: str) -> bool:
    """True when disk still holds the refresh token this restore flight started with.

    Empty ``expected_refresh_token`` skips the check (callers that only know
    user_id). Non-empty requires an exact match so a rotated same-user session
    is neither cleared nor overwritten.
    """
    expected = str(expected_refresh_token or "")
    if not expected:
        return True
    if current is None:
        return False
    return str(current.get("refresh_token") or "") == expected


def load_model_configs() -> list[dict[str, Any]]:
    data = _ensure_models_format(load_config())
    return data.get("models", [])


def load_default_model_id() -> str | None:
    data = _ensure_models_format(load_config())
    models = data.get("models", [])
    default = data.get("default", "")
    if default and any(model["id"] == default for model in models):
        return default
    return models[0]["id"] if models else None


def _upsert_model(data: dict[str, Any], entry: dict[str, Any]) -> None:
    models = data.get("models", [])
    for index, model in enumerate(models):
        if model["id"] == entry["id"]:
            models[index] = entry
            break
    else:
        models.append(entry)
    data["models"] = models
    if not data.get("default") or not any(model["id"] == data["default"] for model in models):
        data["default"] = models[0]["id"]


def save_model_entry(entry: dict[str, Any]) -> None:
    _update_config(lambda data: _upsert_model(data, entry))


def remove_model_entry(model_id: str) -> bool:
    removed = False

    def update(data: dict[str, Any]) -> bool:
        nonlocal removed
        models = data.get("models", [])
        if len(models) <= 1 or not any(model["id"] == model_id for model in models):
            return False
        data["models"] = [model for model in models if model["id"] != model_id]
        if data.get("default") == model_id:
            data["default"] = data["models"][0]["id"] if data["models"] else ""
        removed = True
        return True

    _update_config(update)
    return removed


def set_default_model(model_id: str) -> None:
    def update(data: dict[str, Any]) -> bool:
        if not any(model["id"] == model_id for model in data.get("models", [])):
            return False
        data["default"] = model_id
        return True

    _update_config(update)


def load_fallback_model_id() -> str:
    data = _ensure_models_format(load_config())
    fallback = data.get("fallback", "")
    models = data.get("models", [])
    if fallback and any(model["id"] == fallback for model in models):
        return fallback
    return ""


def set_fallback_model(model_id: str) -> None:
    def update(data: dict[str, Any]) -> bool:
        if model_id and not any(model["id"] == model_id for model in data.get("models", [])):
            return False
        data["fallback"] = model_id
        return True

    _update_config(update)


def save_model_config(config: dict[str, Any]) -> None:
    entry = dict(config)
    if "id" not in entry:
        entry["id"] = entry.get("provider_name", "default")
    save_model_entry(entry)


def load_model_config() -> dict[str, Any] | None:
    configs = load_model_configs()
    if not configs:
        return None
    default_id = load_default_model_id()
    return next((model for model in configs if model["id"] == default_id), configs[0])


def load_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists() and _OLD_CONFIG_FILE.exists():
        try:
            _OLD_CONFIG_FILE.rename(CONFIG_FILE)
        except OSError:
            logger.warning("config migration rename failed", exc_info=True)
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


_DATA_SOURCE_ENV_KEYS = (("tushare_token", "TUSHARE_TOKEN"), ("tickflow_api_key", "TICKFLOW_API_KEY"))


def seed_data_source_env() -> None:
    """把本机配置的数据源凭据写进进程环境，已有的环境变量优先。

    登录用户在 ``get_credential`` 里只查云端凭据、不回退本机配置（防多用户串号），
    本机单用户进程（CLI、无界面执行、公开 MCP）靠这一步让 ``wyckoff config`` 的值生效。
    """
    cfg = load_config()
    for key, env_key in _DATA_SOURCE_ENV_KEYS:
        value = str(cfg.get(key, "") or "").strip()
        if value:
            os.environ.setdefault(env_key, value)


def _fingerprint(secret: Any) -> str:
    return hashlib.sha256(str(secret).encode("utf-8")).hexdigest()


def _drop_seeded_env(key: str, value: Any) -> None:
    env_key = dict(_DATA_SOURCE_ENV_KEYS).get(key)
    if env_key and os.environ.get(env_key) == value:
        del os.environ[env_key]


def _purge_cloud_synced(data: dict[str, Any], *, keep_user_id: str = "") -> None:
    record = data.get(_CLOUD_SYNCED_KEY)
    if not isinstance(record, dict) or (keep_user_id and record.get("user_id") == keep_user_id):
        return
    del data[_CLOUD_SYNCED_KEY]
    for key, fingerprint in (record.get("data_sources") or {}).items():
        value = data.get(key)
        if value and _fingerprint(value) == fingerprint:
            del data[key]
            _drop_seeded_env(key, value)
    if "models" not in data:
        return
    synced = record.get("models") or {}
    data["models"] = [m for m in data["models"] if synced.get(m["id"]) != _fingerprint(m.get("api_key", ""))]
    ids = {model["id"] for model in data["models"]}
    if data.get("default") not in ids:
        data["default"] = data["models"][0]["id"] if data["models"] else ""
    if data.get("fallback") not in ids:
        data["fallback"] = ""


def _cloud_synced_record(data: dict[str, Any], user_id: str) -> dict[str, Any]:
    # A record left by another account means a pull outlived its logout.
    _purge_cloud_synced(data, keep_user_id=user_id)
    return data.setdefault(_CLOUD_SYNCED_KEY, {"user_id": user_id, "data_sources": {}, "models": {}})


def _disk_session_matches(user_id: str) -> bool:
    """True when session.json still belongs to user_id (read under caller's locks)."""
    return _same_session_user(_read_session_file(), user_id)


def save_cloud_data_source(user_id: str, key: str, value: str) -> bool:
    wrote = False

    def update(data: dict[str, Any]) -> bool:
        nonlocal wrote
        # Config lock is held here; session is flipped/cleared by login/logout under
        # _AUTH_IDENTITY_LOCK. Refuse if disk identity already moved — otherwise a
        # pull that passed _session_still_belongs_to before the switch still writes
        # Alice's TickFlow/Tushare into Bob's machine (#596/#610 residual).
        if not _disk_session_matches(user_id):
            logger.warning("refusing cloud data-source write: disk identity != %s", user_id)
            return False
        record = _cloud_synced_record(data, user_id)
        data[key] = value
        record["data_sources"][key] = _fingerprint(value)
        wrote = True
        return True

    _update_config(update)
    return wrote


def save_cloud_model_entry(user_id: str, entry: dict[str, Any]) -> bool:
    wrote = False

    def update(data: dict[str, Any]) -> bool:
        nonlocal wrote
        if not _disk_session_matches(user_id):
            logger.warning("refusing cloud model write: disk identity != %s", user_id)
            return False
        record = _cloud_synced_record(data, user_id)
        _upsert_model(data, entry)
        record["models"][entry["id"]] = _fingerprint(entry.get("api_key", ""))
        wrote = True
        return True

    _update_config(update)
    return wrote


def adopt_cloud_values(user_id: str, data_sources: dict[str, str], model_keys: dict[str, str]) -> None:
    """认领升级前拉取、没有来源记录的值：只有与该账号云端值相同才算它的。"""

    def update(data: dict[str, Any]) -> bool:
        if not _disk_session_matches(user_id):
            logger.warning("refusing cloud adopt: disk identity != %s", user_id)
            return False
        record = _cloud_synced_record(data, user_id)
        for key, value in data_sources.items():
            if value and data.get(key) == value:
                record["data_sources"][key] = _fingerprint(value)
        for model in data.get("models", []):
            api_key = model_keys.get(model["id"])
            if api_key and model.get("api_key") == api_key:
                record["models"][model["id"]] = _fingerprint(api_key)
        return True

    _update_config(update)


def clear_cloud_synced_config(*, keep_user_id: str = "") -> None:
    """移除云端拉来且未被改动的值；``keep_user_id`` 名下的记录保留。"""

    def update(data: dict[str, Any]) -> bool:
        if _CLOUD_SYNCED_KEY not in data:
            return False
        _purge_cloud_synced(data, keep_user_id=keep_user_id)
        return True

    _update_config(update)


def save_config_key(key: str, value: Any) -> None:
    if key in TIMEOUT_CONFIG_SPECS:
        value = coerce_timeout_config_value(key, value)

    def update(data: dict[str, Any]) -> None:
        data[key] = value

    _update_config(update)


# 模型空闲/首 token 超时与工具执行超时（秒）。控制面板 / TUI / CLI 均可改。
DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS = 120
DEFAULT_TOOL_TIMEOUT_SECONDS = 60
TIMEOUT_CONFIG_SPECS: dict[str, tuple[int, int, int]] = {
    # key: (default, min, max)
    "stream_chunk_timeout_seconds": (DEFAULT_STREAM_CHUNK_TIMEOUT_SECONDS, 10, 600),
    "tool_timeout_seconds": (DEFAULT_TOOL_TIMEOUT_SECONDS, 5, 300),
}


def coerce_timeout_config_value(key: str, value: Any) -> int:
    """Validate and clamp a timeout config value; raises ValueError on bad input."""
    if key not in TIMEOUT_CONFIG_SPECS:
        raise ValueError(f"unknown timeout key: {key}")
    default, min_v, max_v = TIMEOUT_CONFIG_SPECS[key]
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        parsed = int(float(str(value).strip()))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是整数秒") from exc
    if parsed < min_v or parsed > max_v:
        raise ValueError(f"{key} 须在 {min_v}–{max_v} 秒之间")
    return parsed


def get_stream_chunk_timeout_seconds(config: dict[str, Any] | None = None) -> float:
    return float(_get_timeout_seconds("stream_chunk_timeout_seconds", config))


def get_tool_timeout_seconds(config: dict[str, Any] | None = None) -> float:
    return float(_get_timeout_seconds("tool_timeout_seconds", config))


def timeout_config_defaults() -> dict[str, int]:
    return {key: spec[0] for key, spec in TIMEOUT_CONFIG_SPECS.items()}


def _get_timeout_seconds(key: str, config: dict[str, Any] | None = None) -> int:
    default, min_v, max_v = TIMEOUT_CONFIG_SPECS[key]
    cfg = config if config is not None else load_config()
    raw = cfg.get(key, default)
    try:
        parsed = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return max(min_v, min(max_v, parsed))


def _create_client():
    from supabase import create_client

    from integrations.supabase_base import client_options

    # Same options as create_user_client: timeouts + no background RT rotation.
    return create_client(SUPABASE_ANON_URL, SUPABASE_ANON_KEY, options=client_options())


def _invalid_session_error(exc: Exception) -> bool:
    """True when the failure means the presented session/refresh is dead.

    Substring ``expired`` / ``invalid`` alone are too broad: TLS
    ``certificate has expired`` and proxy ``invalid JSON`` would clear a still-
    valid same-user session (RT CAS does not help — disk still holds the
    pre-flight refresh). Match auth/session-shaped markers only.

    Do **not** match bare ``refresh_token``: supabase_auth wraps non-JSON HTTP
    500 on ``/token?grant_type=refresh_token`` as AuthUnknownError whose
    ``str()`` embeds that URL (via httpx ``raise_for_status``). Treating that
    as session-dead deletes a still-valid ``session.json`` on a transient
    gateway blip during desktop ``account`` → ``restore_session``.
    """
    text = str(exc).lower()
    markers = (
        "invalid refresh",
        "invalid_refresh",
        "invalid jwt",
        "invalid token",
        "token is invalid",
        "token invalid",
        "token expired",
        "token is expired",
        "jwt expired",
        "access token expired",
        "session expired",
        "refresh token",
        "already used",
        "token revoked",
        "session revoked",
        "user revoked",
    )
    return any(marker in text for marker in markers)


def _update_config(update: Callable[[dict[str, Any]], bool | None]) -> None:
    """在同一把跨进程锁内完成 read-modify-write，避免多个桌面实例互相覆盖。"""
    with _write_lock(CONFIG_FILE, _CONFIG_THREAD_LOCK):
        data = _ensure_models_format(_load_config_for_update())
        if update(data) is False:
            return
        _atomic_write_json(CONFIG_FILE, data, indent=2)


def _load_config_for_update() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        # 读失败时绝不能用一个空对象覆盖原文件；保留现场供用户恢复。
        raise RuntimeError(f"配置文件无法读取，拒绝覆盖: {CONFIG_FILE}") from exc


@contextmanager
def _write_lock(path: Path, thread_lock: threading.RLock) -> Iterator[None]:
    """进程内用 RLock，进程间用系统文件锁；锁文件本身不承载配置内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with thread_lock, lock_path.open("a+b") as lock_file:
        _lock_file(lock_file)
        try:
            yield
        finally:
            _unlock_file(lock_file)


def _lock_file(lock_file: Any) -> None:
    if os.name == "nt":
        import msvcrt

        lock_file.seek(0)
        if not lock_file.read(1):
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        return
    import fcntl

    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)


def _unlock_file(lock_file: Any) -> None:
    if os.name == "nt":
        import msvcrt

        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: dict[str, Any], *, indent: int | None = None) -> None:
    """同目录临时文件落盘后原子替换，读者只会看到旧版或完整新版。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            temp_path.chmod(0o600)
        except OSError:
            pass
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _ensure_models_format(data: dict[str, Any]) -> dict[str, Any]:
    if "models" in data:
        return data
    if data.get("provider_name") and data.get("api_key"):
        return _migrate_config(data)
    return data


def _migrate_config(data: dict[str, Any]) -> dict[str, Any]:
    entry = {
        "id": data.get("provider_name", "default"),
        "provider_name": data["provider_name"],
        "api_key": data["api_key"],
        "model": data.get("model", ""),
        "base_url": data.get("base_url", ""),
    }
    migrated = {
        key: value for key, value in data.items() if key not in {"provider_name", "api_key", "model", "base_url"}
    }
    migrated.update({"models": [entry], "default": entry["id"]})
    return migrated
