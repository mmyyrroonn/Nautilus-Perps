"""Out-of-band, non-blocking SMTP Email Notifier, Risk Alerts & Daily Report for Route A Carry."""
from __future__ import annotations

import argparse
import base64
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gzip
import inspect
import json
import logging
import os
from pathlib import Path
import re
import signal
import smtplib
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Sequence
import zlib

from .config import CarryConfigError, CarryPlan, CarryRiskPolicy, load_carry_plan
from .review import _open_readonly_sqlite, load_review_report

_LOG = logging.getLogger(__name__)

_DEFAULT_SUBJECT_PREFIX = "[carry]"
_DEFAULT_SMTP_PORT = 587
_DEFAULT_TIMEOUT_SECS = 15.0
_DEFAULT_POLL_SECS = 5.0
_DEFAULT_ALERT_COOLDOWN_SECS = 1800
_DEFAULT_SLOW_POLL_THRESHOLD = 3
_DEFAULT_DAILY_REPORT_HOUR_UTC = 0
_DEFAULT_DAILY_REPORT_MINUTE_UTC = 5
_DEFAULT_MAX_PARTIAL_RETRIES = 3
_MAX_TRACKED_PIDS = 500
_PNL_QUANT = Decimal("0.0001")

_OPENING_ROLES = frozenset(
    {"MAKER_OPEN", "HEDGE_OPEN", "HEDGE_OPEN_MARKET_FALLBACK", "TAKER_OPEN", "TAKER_OPEN_MARKET_FALLBACK"}
)
_CLOSING_ROLES = frozenset(
    {
        "MAKER_CLOSE",
        "HEDGE_CLOSE",
        "HEDGE_CLOSE_MARKET_FALLBACK",
        "TAKER_CLOSE",
        "TAKER_CLOSE_MARKET_FALLBACK",
        "EMERGENCY_CLOSE_LONG",
        "EMERGENCY_CLOSE_SHORT",
    }
)
_ZERO_FILL_ABORT_PREFIXES = ("entry_aborted", "entry_maker_timeout", "shutdown_aborted")
_NON_NOTIFIABLE_EVENTS = frozenset(
    {
        "position_created",
        "position_fee_reconciled",
        "closing_reverted_to_open",
        "exit_defer_pinned",
        "exit_defer_cleared",
        "close_vacuum_defer_started",
        "ledger_migrated_domain",
    }
)

_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?:api[_-]?key|access[_-]?key|consumer[_-]?key|private[_-]?key|"
    r"pass(?:word|phrase)?|secret|token|authorization|credential|(?:^|_)(?:keys?|pass)(?:$|_))",
    re.IGNORECASE,
)
_CREDENTIAL_URL_RE = re.compile(
    r"\b[a-z][a-z0-9+.-]*://[^\s]+|\b[^\s/:@]+:[^\s/@]+@[^\s]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bBearer\s+[^\s,;]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"\bauthorization\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"\b(api[-_ ]?key|access[-_ ]?key|token|(?:(?:smtp|user|api)[-_]?)?secret|"
    r"pass(?:word|phrase)?)\b[\"']?\s*[:=]\s*"
    r"(?:\"(?:\\.|[^\"\\])*(?:\"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;]+)",
    re.IGNORECASE,
)


class EmailSendError(RuntimeError):
    """Raised on SMTP delivery failure; message is always credential-sanitized."""


class PartialEmailSendError(EmailSendError):
    """Raised when SMTP accepts some recipients and refuses others."""

    def __init__(
        self,
        message: str,
        *,
        refused_recipients: Sequence[str],
        permanent_recipients: Sequence[str] = (),
        accepted_some: bool = True,
    ) -> None:
        super().__init__(message)
        self.refused_recipients: tuple[str, ...] = tuple(str(r) for r in refused_recipients if str(r).strip())
        self.permanent_recipients: tuple[str, ...] = tuple(str(r) for r in permanent_recipients if str(r).strip())
        self.accepted_some: bool = bool(accepted_some)


def _classify_refused_recipients(
    refused: Mapping[Any, Any],
    target_recipients: Sequence[str],
) -> tuple[list[str], list[str], str]:
    """Split SMTP refused recipients into (transient_4xx_or_unknown, permanent_5xx, raw_detail)."""
    lower_to_canon = {r.lower(): r for r in target_recipients}
    transient: list[str] = []
    permanent: list[str] = []
    seen_t: set[str] = set()
    seen_p: set[str] = set()
    parts: list[str] = []
    for raw_addr, info in refused.items():
        clean_addr = _strip_crlf(str(raw_addr))
        canon = lower_to_canon.get(clean_addr.lower(), clean_addr)
        code: int | None = None
        if isinstance(info, (tuple, list)) and info:
            try:
                code = int(info[0])
            except (TypeError, ValueError):
                code = None
        elif isinstance(info, int):
            code = info
        low = canon.lower()
        if code is not None and code >= 500:
            if canon and low not in seen_p:
                seen_p.add(low)
                permanent.append(canon)
        else:
            if canon and low not in seen_t:
                seen_t.add(low)
                transient.append(canon)
        parts.append(f"{canon or clean_addr}: {info}")
    if not transient and not permanent:
        transient = list(target_recipients)
    return transient, permanent, "; ".join(parts)


_PROCESS_STATE_LOCKS_GUARD = threading.Lock()
_PROCESS_STATE_LOCKS: dict[Path, threading.Lock] = {}


class _NotifierStateLock:
    """Intra-process + cross-process advisory file lock for notifier cursor state."""

    def __init__(self, lock_path: Path, *, timeout_secs: float | None = 5.0) -> None:
        self.lock_path = Path(lock_path).resolve()
        self.timeout_secs = timeout_secs
        self._proc_lock: threading.Lock | None = None
        self._fh: Any = None
        self._flock_acquired = False

    def __enter__(self) -> _NotifierStateLock:
        deadline = None if self.timeout_secs is None else (time.monotonic() + max(0.0, float(self.timeout_secs)))
        with _PROCESS_STATE_LOCKS_GUARD:
            proc_lock = _PROCESS_STATE_LOCKS.setdefault(self.lock_path, threading.Lock())
        if deadline is None:
            proc_lock.acquire()
        else:
            rem = max(0.0, deadline - time.monotonic())
            if not proc_lock.acquire(timeout=rem):
                raise TimeoutError(f"timed out acquiring notifier process lock {self.lock_path}")
        self._proc_lock = proc_lock
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.lock_path.open("a+b")
            self._fh.seek(0, os.SEEK_END)
            if self._fh.tell() == 0:
                self._fh.write(b"0")
                self._fh.flush()
            while True:
                self._fh.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._flock_acquired = True
                    break
                except OSError:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out acquiring notifier OS lock {self.lock_path}") from None
                    time.sleep(0.02)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        try:
            if self._fh is not None and not self._fh.closed:
                try:
                    if self._flock_acquired:
                        self._fh.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                finally:
                    self._flock_acquired = False
                    self._fh.close()
        finally:
            self._fh = None
            if self._proc_lock is not None:
                self._proc_lock.release()
                self._proc_lock = None


def load_dotenv_if_available(env_file: Path | None = None) -> bool:
    """Optionally load .env without overriding explicit process environment variables."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    target = env_file
    if target is None:
        raw_env_file = os.environ.get("CARRY_ENV_FILE", "").strip()
        if raw_env_file:
            target = Path(raw_env_file)
    try:
        if target is not None:
            return bool(load_dotenv(target, override=False))
        return bool(load_dotenv(override=False))
    except OSError:
        return False


def _strip_crlf(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").strip()


def _first_defined(environ: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        val = environ.get(key)
        if isinstance(val, str):
            trimmed = val.strip()
            if trimmed:
                return trimmed
    return None


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return default


def _parse_optional_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return None


def _parse_int(raw: str | None, default: int, *, lo: int, hi: int) -> int:
    if raw is None:
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    if lo <= val <= hi:
        return val
    return default


def _parse_float_clamped(raw: str | None, default: float, *, lo: float, hi: float) -> float:
    if raw is None:
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if val != val:  # NaN
        return default
    return max(lo, min(hi, val))


def _parse_recipients(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        cleaned = _strip_crlf(part)
        if not cleaned or "@" not in cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return tuple(out)


def _parse_daily_schedule_utc(environ: Mapping[str, str]) -> tuple[int, int]:
    raw_hour = _first_defined(environ, "CARRY_DAILY_REPORT_HOUR_UTC")
    raw_min = _first_defined(environ, "CARRY_DAILY_REPORT_MINUTE_UTC")
    hour = _DEFAULT_DAILY_REPORT_HOUR_UTC
    minute = _DEFAULT_DAILY_REPORT_MINUTE_UTC
    if raw_hour is not None:
        if ":" in raw_hour:
            parts = raw_hour.split(":", 1)
            try:
                h_val = int(parts[0].strip())
                m_val = int(parts[1].strip())
                if 0 <= h_val <= 23 and 0 <= m_val <= 59:
                    hour, minute = h_val, m_val
            except ValueError:
                pass
        else:
            parsed_h = _parse_int(raw_hour, -1, lo=0, hi=23)
            if parsed_h >= 0:
                hour = parsed_h
                minute = 0
    if raw_min is not None:
        parsed_m = _parse_int(raw_min, -1, lo=0, hi=59)
        if parsed_m >= 0:
            minute = parsed_m
    return hour, minute


def sanitize_error(
    detail: Any,
    *,
    secrets: Iterable[str] = (),
    environ: Mapping[str, str] | None = None,
    max_length: int = 300,
) -> str:
    """Return a single-line, credential-free error summary; never raises."""
    try:
        if isinstance(detail, BaseException):
            raw_msg = f"{type(detail).__name__}: {detail}".strip()
        else:
            raw_msg = str(detail)
        if not raw_msg:
            raw_msg = "unavailable error detail"

        secret_values: set[str] = set()
        for item in secrets:
            if isinstance(item, str) and len(item) >= 4:
                secret_values.add(item)
                try:
                    b64 = base64.b64encode(item.encode("utf-8")).decode("ascii")
                    if len(b64) >= 4:
                        secret_values.add(b64)
                except Exception:
                    pass
        env_src = os.environ if environ is None else environ
        for k, v in env_src.items():
            if isinstance(v, str) and len(v) >= 4 and _SENSITIVE_ENV_KEY_RE.search(str(k)):
                secret_values.add(v)

        sanitized = raw_msg
        for sec in sorted(secret_values, key=len, reverse=True):
            sanitized = sanitized.replace(sec, "[redacted-secret]")

        sanitized = _CREDENTIAL_URL_RE.sub("[redacted-url]", sanitized)
        sanitized = _AUTH_HEADER_RE.sub("authorization=[redacted]", sanitized)
        sanitized = _BEARER_RE.sub("Bearer [redacted]", sanitized)
        sanitized = _KV_SECRET_RE.sub(r"\1=[redacted]", sanitized)
        sanitized = re.sub(r"[\s\x00-\x1f\x7f]+", " ", sanitized).strip()
        if len(sanitized) > max_length:
            sanitized = sanitized[: max_length - 3] + "..."
        return sanitized or "unavailable error detail"
    except Exception:
        return "unavailable error detail"


@dataclass(frozen=True)
class EmailConfig:
    enabled: bool
    host: str | None = None
    port: int = _DEFAULT_SMTP_PORT
    secure: bool = False
    use_tls: bool | None = None
    user: str | None = None
    password: str | None = field(default=None, repr=False)
    from_addr: str = "no-reply@localhost"
    recipients: tuple[str, ...] = ()
    subject_prefix: str = _DEFAULT_SUBJECT_PREFIX
    timeout_secs: float = _DEFAULT_TIMEOUT_SECS
    poll_secs: float = _DEFAULT_POLL_SECS
    alert_cooldown_secs: int = _DEFAULT_ALERT_COOLDOWN_SECS
    slow_poll_fail_alert_threshold: int = _DEFAULT_SLOW_POLL_THRESHOLD
    daily_report_enabled: bool = True
    daily_report_hour_utc: int = _DEFAULT_DAILY_REPORT_HOUR_UTC
    daily_report_minute_utc: int = _DEFAULT_DAILY_REPORT_MINUTE_UTC

    def safe_summary(self) -> dict[str, Any]:
        """Return a credential-safe summary dict suitable for logs and CLI output."""
        return {
            "enabled": self.enabled,
            "host": self.host,
            "port": self.port,
            "secure": self.secure,
            "use_tls": self.use_tls,
            "user": self.user,
            "password_set": bool(self.password),
            "from_addr": self.from_addr,
            "recipients": list(self.recipients),
            "subject_prefix": self.subject_prefix,
            "daily_report_enabled": self.daily_report_enabled,
            "daily_report_utc": f"{self.daily_report_hour_utc:02d}:{self.daily_report_minute_utc:02d}",
        }


def load_email_config(
    environ: Mapping[str, str] | None = None,
    *,
    load_env: bool = False,
    env_file: Path | None = None,
) -> EmailConfig:
    """Parse SMTP & notification settings matching m6 monitor env conventions."""
    if environ is None and load_env:
        load_dotenv_if_available(env_file)
    env = os.environ if environ is None else environ

    recipients = _parse_recipients(
        _first_defined(env, "ALERT_EMAIL_TO", "EMAIL_ALERT_TO", "EMAIL_TO", "SMTP_TO")
    )
    host_raw = _first_defined(env, "ALERT_SMTP_HOST", "SMTP_HOST")
    host = _strip_crlf(host_raw) if host_raw else None
    port = _parse_int(
        _first_defined(env, "ALERT_SMTP_PORT", "SMTP_PORT"),
        _DEFAULT_SMTP_PORT,
        lo=1,
        hi=65535,
    )
    secure = _parse_bool(
        _first_defined(env, "ALERT_SMTP_SECURE", "SMTP_SECURE", "SMTP_USE_SSL"),
        port == 465,
    )
    use_tls = _parse_optional_bool(_first_defined(env, "ALERT_SMTP_USE_TLS", "SMTP_USE_TLS"))
    user_raw = _first_defined(env, "ALERT_SMTP_USER", "SMTP_USER", "SMTP_USERNAME")
    user = _strip_crlf(user_raw) if user_raw else None
    password = _first_defined(env, "ALERT_SMTP_PASS", "SMTP_PASS", "SMTP_PASSWORD")

    from_raw = _first_defined(env, "ALERT_EMAIL_FROM", "SMTP_FROM")
    if from_raw:
        from_addr = _strip_crlf(from_raw)
    elif user:
        from_addr = user
    else:
        from_addr = "no-reply@localhost"

    prefix_raw = _first_defined(env, "ALERT_EMAIL_SUBJECT_PREFIX", "SMTP_SUBJECT_PREFIX")
    subject_prefix = _strip_crlf(prefix_raw) if prefix_raw else _DEFAULT_SUBJECT_PREFIX

    has_transport = bool(host and recipients)
    desired = _parse_bool(_first_defined(env, "ENABLE_EMAIL_ALERTS", "ENABLE_ALERT_EMAILS"), has_transport)
    enabled = bool(desired and has_transport)

    daily_enabled = _parse_bool(_first_defined(env, "CARRY_DAILY_REPORT_ENABLED"), True)
    daily_hour, daily_minute = _parse_daily_schedule_utc(env)
    timeout_secs = _parse_float_clamped(
        _first_defined(env, "CARRY_EMAIL_TIMEOUT_SECS"), _DEFAULT_TIMEOUT_SECS, lo=1.0, hi=120.0
    )
    poll_secs = _parse_float_clamped(
        _first_defined(env, "CARRY_EMAIL_POLL_SECS"), _DEFAULT_POLL_SECS, lo=1.0, hi=300.0
    )
    cooldown_secs = _parse_int(
        _first_defined(env, "CARRY_EMAIL_ALERT_COOLDOWN_SECS"),
        _DEFAULT_ALERT_COOLDOWN_SECS,
        lo=0,
        hi=86400,
    )
    slow_threshold = _parse_int(
        _first_defined(env, "CARRY_SLOW_POLL_FAIL_ALERT_THRESHOLD"),
        _DEFAULT_SLOW_POLL_THRESHOLD,
        lo=1,
        hi=50,
    )

    return EmailConfig(
        enabled=enabled,
        host=host,
        port=port,
        secure=secure,
        use_tls=use_tls,
        user=user,
        password=password,
        from_addr=from_addr,
        recipients=recipients,
        subject_prefix=subject_prefix,
        timeout_secs=timeout_secs,
        poll_secs=poll_secs,
        alert_cooldown_secs=cooldown_secs,
        slow_poll_fail_alert_threshold=slow_threshold,
        daily_report_enabled=daily_enabled,
        daily_report_hour_utc=daily_hour,
        daily_report_minute_utc=daily_minute,
    )


class SmtpEmailSender:
    """Zero-dependency stdlib SMTP/SMTPS/STARTTLS delivery with strict credential sanitization."""

    def __init__(self, config: EmailConfig) -> None:
        self.config = config

    def build_subject(self, subject: str) -> str:
        clean_sub = _strip_crlf(subject) or "Notification"
        prefix = _strip_crlf(self.config.subject_prefix)
        if not prefix:
            return clean_sub
        if clean_sub.startswith(prefix):
            return clean_sub
        return f"{prefix} {clean_sub}"

    def _collect_secrets(self) -> list[str]:
        secrets: list[str] = []
        if self.config.password:
            secrets.append(self.config.password)
            if self.config.user:
                plain = f"\x00{self.config.user}\x00{self.config.password}"
                secrets.append(base64.b64encode(plain.encode("utf-8")).decode("ascii"))
        return secrets

    def send(
        self,
        subject: str,
        body: str,
        *,
        recipients: Sequence[str] | None = None,
        timeout_secs: float | None = None,
    ) -> None:
        cfg = self.config
        raw_targets = cfg.recipients if recipients is None else recipients
        target_recipients = tuple(_strip_crlf(str(r)) for r in raw_targets if _strip_crlf(str(r)))
        if not cfg.enabled or not cfg.host or not target_recipients:
            raise EmailSendError("email transport is not configured or disabled")

        from email.message import EmailMessage

        msg = EmailMessage()
        msg["From"] = _strip_crlf(cfg.from_addr)
        msg["To"] = ", ".join(target_recipients)
        msg["Subject"] = self.build_subject(subject)
        msg.set_content(body, charset="utf-8")

        eff_timeout = cfg.timeout_secs if timeout_secs is None else max(0.1, float(timeout_secs))
        ssl_ctx = ssl.create_default_context()
        secrets = self._collect_secrets()
        refused: Mapping[str, Any] = {}
        def _handle_refused(
            raw_refused: Mapping[Any, Any], *, accepted_some: bool, fallback_exc: Exception | None = None
        ) -> None:
            transient, permanent, detail = _classify_refused_recipients(raw_refused, target_recipients)
            clean_detail = sanitize_error(detail or fallback_exc or "", secrets=secrets)
            if permanent:
                _LOG.warning(
                    "[carry.notifier] dropping permanently refused SMTP recipients (%s): %s",
                    ", ".join(permanent),
                    clean_detail,
                )
            if not transient and permanent:
                if accepted_some:
                    return
                raise PartialEmailSendError(
                    f"permanent SMTP refusal ({len(permanent)}/{len(target_recipients)}): {clean_detail}",
                    refused_recipients=(),
                    permanent_recipients=permanent,
                    accepted_some=False,
                ) from None
            raise PartialEmailSendError(
                f"partial SMTP refusal ({len(transient)}/{len(target_recipients)}): {clean_detail}",
                refused_recipients=transient,
                permanent_recipients=permanent,
                accepted_some=accepted_some,
            ) from None

        try:
            if cfg.secure:
                with smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=eff_timeout, context=ssl_ctx) as server:
                    if cfg.user and cfg.password:
                        server.login(cfg.user, cfg.password)
                    refused = server.send_message(msg, from_addr=cfg.from_addr, to_addrs=list(target_recipients)) or {}
            else:
                with smtplib.SMTP(cfg.host, cfg.port, timeout=eff_timeout) as server:
                    server.ehlo()
                    if cfg.use_tls is True or (cfg.use_tls is None and server.has_extn("starttls")):
                        server.starttls(context=ssl_ctx)
                        server.ehlo()
                    if cfg.user and cfg.password:
                        server.login(cfg.user, cfg.password)
                    refused = server.send_message(msg, from_addr=cfg.from_addr, to_addrs=list(target_recipients)) or {}
            if refused:
                _handle_refused(refused, accepted_some=True)
        except PartialEmailSendError:
            raise
        except smtplib.SMTPRecipientsRefused as exc:
            _handle_refused(getattr(exc, "recipients", {}) or {}, accepted_some=False, fallback_exc=exc)
        except Exception as exc:
            raise EmailSendError(sanitize_error(exc, secrets=secrets)) from None


@dataclass
class NotifierState:
    last_seq: int = 0
    db_created_ts: int | None = None
    first_seen_ts: int | None = None
    last_daily_report_utc_day: str | None = None
    alert_last_sent: dict[str, int] = field(default_factory=dict)
    notified_open_pids: list[str] = field(default_factory=list)
    notified_closed_pids: list[str] = field(default_factory=list)
    pending_recipients: dict[str, list[str]] = field(default_factory=dict)
    pending_retry_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "last_seq": int(self.last_seq),
            "db_created_ts": self.db_created_ts,
            "first_seen_ts": self.first_seen_ts,
            "last_daily_report_utc_day": self.last_daily_report_utc_day,
            "alert_last_sent": {str(k): int(v) for k, v in self.alert_last_sent.items()},
            "notified_open_pids": self.notified_open_pids[-_MAX_TRACKED_PIDS :],
            "notified_closed_pids": self.notified_closed_pids[-_MAX_TRACKED_PIDS :],
            "pending_recipients": {
                str(k): [str(r) for r in v if str(r).strip()]
                for k, v in self.pending_recipients.items()
                if v
            },
            "pending_retry_counts": {
                str(k): int(v)
                for k, v in self.pending_retry_counts.items()
                if int(v) > 0 and str(k) in self.pending_recipients
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> NotifierState:
        last_seq = max(0, int(raw.get("last_seq") or 0))
        db_created_raw = raw.get("db_created_ts")
        db_created_ts = int(db_created_raw) if db_created_raw is not None else None
        first_seen_raw = raw.get("first_seen_ts")
        first_seen_ts = int(first_seen_raw) if first_seen_raw is not None else None
        last_day_raw = raw.get("last_daily_report_utc_day")
        last_day = str(last_day_raw) if last_day_raw else None
        alerts_raw = raw.get("alert_last_sent")
        alert_last_sent: dict[str, int] = {}
        if isinstance(alerts_raw, Mapping):
            for k, v in alerts_raw.items():
                try:
                    alert_last_sent[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
        open_pids = [str(x) for x in (raw.get("notified_open_pids") or []) if x][-_MAX_TRACKED_PIDS :]
        closed_pids = [str(x) for x in (raw.get("notified_closed_pids") or []) if x][-_MAX_TRACKED_PIDS :]
        pending_raw = raw.get("pending_recipients")
        pending_recipients: dict[str, list[str]] = {}
        if isinstance(pending_raw, Mapping):
            for k, v in pending_raw.items():
                if isinstance(v, (list, tuple)):
                    cleaned = [str(r).strip() for r in v if str(r).strip()]
                    if cleaned:
                        pending_recipients[str(k)] = cleaned
        pending_retries_raw = raw.get("pending_retry_counts")
        pending_retry_counts: dict[str, int] = {}
        if isinstance(pending_retries_raw, Mapping):
            for k, v in pending_retries_raw.items():
                ks = str(k)
                if ks in pending_recipients:
                    try:
                        cnt = int(v)
                    except (TypeError, ValueError):
                        continue
                    if cnt > 0:
                        pending_retry_counts[ks] = cnt
        return cls(
            last_seq=last_seq,
            db_created_ts=db_created_ts,
            first_seen_ts=first_seen_ts,
            last_daily_report_utc_day=last_day,
            alert_last_sent=alert_last_sent,
            notified_open_pids=open_pids,
            notified_closed_pids=closed_pids,
            pending_recipients=pending_recipients,
            pending_retry_counts=pending_retry_counts,
        )

    def mark_open_notified(self, pid: str) -> None:
        if pid not in self.notified_open_pids:
            self.notified_open_pids.append(pid)
            if len(self.notified_open_pids) > _MAX_TRACKED_PIDS:
                self.notified_open_pids = self.notified_open_pids[-_MAX_TRACKED_PIDS :]

    def mark_closed_notified(self, pid: str) -> None:
        if pid not in self.notified_closed_pids:
            self.notified_closed_pids.append(pid)
            if len(self.notified_closed_pids) > _MAX_TRACKED_PIDS:
                self.notified_closed_pids = self.notified_closed_pids[-_MAX_TRACKED_PIDS :]


def default_notifier_state_path(state_path: Path) -> Path:
    resolved = Path(state_path).resolve()
    return Path(f"{resolved}.notifier_state.json")


def _load_notifier_state(path: Path, logger: logging.Logger) -> NotifierState:
    if not path.is_file():
        return NotifierState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return NotifierState()
        return NotifierState.from_dict(raw)
    except Exception as exc:
        logger.warning("[carry.notifier] failed reading state %s: %s", path, sanitize_error(exc))
        return NotifierState()


def _save_notifier_state(path: Path, state: NotifierState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _fmt_utc(ts_s: int | None) -> str:
    if ts_s is None or ts_s <= 0:
        return "-"
    return datetime.fromtimestamp(int(ts_s), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _utc_day(ts_s: int) -> str:
    return datetime.fromtimestamp(int(ts_s), tz=timezone.utc).strftime("%Y-%m-%d")


def _scheduled_daily_ts(now_s: int, hour_utc: int, minute_utc: int) -> int:
    dt_now = datetime.fromtimestamp(int(now_s), tz=timezone.utc)
    sched = datetime(dt_now.year, dt_now.month, dt_now.day, hour_utc, minute_utc, 0, tzinfo=timezone.utc)
    return int(sched.timestamp())


def _safe_json_loads(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _safe_dec(raw: Any, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(raw))
    except Exception:
        return default


def _safe_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val == val else None


def _fmt_opt_float(val: float | None, fmt: str = "{:.2f}", suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{fmt.format(val)}{suffix}"


def _calc_leg_vwaps(orders: Sequence[Mapping[str, Any]], *, iid_long: str, iid_short: str) -> dict[str, Any]:
    open_l_qty = Decimal("0")
    open_l_notional = Decimal("0")
    open_s_qty = Decimal("0")
    open_s_notional = Decimal("0")
    close_l_qty = Decimal("0")
    close_l_notional = Decimal("0")
    close_s_qty = Decimal("0")
    close_s_notional = Decimal("0")

    for row in orders:
        filled = _safe_dec(row.get("filled_base_qty"))
        px = _safe_dec(row.get("price")) if row.get("price") is not None else Decimal("0")
        if filled <= 0 or px <= 0:
            continue
        role = str(row.get("role") or "")
        iid = str(row.get("instrument_id") or "")
        side = str(row.get("side") or "")
        if role in _OPENING_ROLES:
            if iid == iid_long and side == "BUY":
                open_l_qty += filled
                open_l_notional += filled * px
            elif iid == iid_short and side == "SELL":
                open_s_qty += filled
                open_s_notional += filled * px
        elif role in _CLOSING_ROLES:
            if iid == iid_long and side == "SELL":
                close_l_qty += filled
                close_l_notional += filled * px
            elif iid == iid_short and side == "BUY":
                close_s_qty += filled
                close_s_notional += filled * px

    return {
        "open_long_qty": open_l_qty,
        "open_long_vwap": float(open_l_notional / open_l_qty) if open_l_qty > 0 else None,
        "open_short_qty": open_s_qty,
        "open_short_vwap": float(open_s_notional / open_s_qty) if open_s_qty > 0 else None,
        "close_long_qty": close_l_qty,
        "close_long_vwap": float(close_l_notional / close_l_qty) if close_l_qty > 0 else None,
        "close_short_qty": close_s_qty,
        "close_short_vwap": float(close_s_notional / close_s_qty) if close_s_qty > 0 else None,
    }


def _is_zero_fill_aborted_entry(
    pos: Mapping[str, Any],
    orders: Sequence[Mapping[str, Any]],
    *,
    prev_status: str | None = None,
) -> bool:
    if str(pos.get("status") or "") != "CLOSED":
        return False
    reason = str(pos.get("close_reason") or "").strip()
    if not reason.startswith(_ZERO_FILL_ABORT_PREFIXES):
        return False
    if prev_status is not None and prev_status != "OPENING":
        return False
    if _safe_dec(pos.get("realized_pnl_usd")) != Decimal("0") or _safe_dec(pos.get("fee_usd")) != Decimal("0"):
        return False
    return not any(_safe_dec(o.get("filled_base_qty")) > Decimal("0") for o in orders)


def _max_snapshot_age_secs(plan: CarryPlan | None) -> int:
    if plan is not None:
        return max(2 * int(plan.runtime.slow_poll_secs), 180)
    return 300


def _extract_snap_meta_ts(snap: Mapping[str, Any] | None) -> int | None:
    if not isinstance(snap, Mapping):
        return None
    meta = snap.get("_meta")
    if isinstance(meta, Mapping) and meta.get("ts") is not None:
        try:
            val = int(float(meta["ts"]))
            return val if val > 0 else None
        except (TypeError, ValueError):
            return None
    return None


def _fresh_leg_snap(
    leg: Any,
    *,
    now_s: int,
    max_age_secs: int,
    fallback_ts: int | None = None,
) -> Mapping[str, Any] | None:
    if not isinstance(leg, Mapping):
        return None
    raw_ts = leg.get("fetched_ts")
    ts_val: int | None = None
    if raw_ts is not None and not isinstance(raw_ts, bool):
        try:
            parsed = int(float(raw_ts))
            if parsed > 0:
                ts_val = parsed
        except (TypeError, ValueError):
            ts_val = None
    if ts_val is None and fallback_ts is not None and fallback_ts > 0:
        ts_val = int(fallback_ts)
    if ts_val is not None and (int(now_s) - ts_val) > int(max_age_secs):
        return None
    return leg


_SLOW_SNAPSHOT_DATE_RE = re.compile(r"^slow_snapshots_(\d{4})(\d{2})(\d{2})\.jsonl\.gz$")


def _load_latest_recorded_market_snapshot(
    record_dir: Path | None,
    *,
    now_s: int,
    max_age_secs: int = 300,
) -> dict[str, Any]:
    if record_dir is None or not Path(record_dir).is_dir():
        return {}
    rec_root = Path(record_dir)
    files = sorted(rec_root.glob("slow_snapshots_*.jsonl.gz"), reverse=True)[:2]
    latest_rec: dict[str, Any] | None = None
    latest_path = rec_root / "latest_slow_snapshot.json"
    if latest_path.is_file():
        try:
            rec = json.loads(latest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            rec = None
        if isinstance(rec, dict) and rec.get("legs") is not None:
            newest_gz_newer = False
            if files:
                try:
                    newest_gz_newer = files[0].stat().st_mtime > (latest_path.stat().st_mtime + 1.0)
                except OSError:
                    newest_gz_newer = False
            if not newest_gz_newer:
                latest_rec = rec
    if latest_rec is None:
        cutoff_ts = int(now_s) - int(max_age_secs)
        for fpath in files:
            m = _SLOW_SNAPSHOT_DATE_RE.match(fpath.name)
            if m is not None:
                try:
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    eod_ts = int(datetime(y, mo, d, 23, 59, 59, tzinfo=timezone.utc).timestamp())
                except ValueError:
                    eod_ts = None
                if eod_ts is not None and eod_ts < cutoff_ts:
                    continue
            tail_lines: deque[str] = deque(maxlen=2)
            try:
                with gzip.open(fpath, mode="rt", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line:
                            tail_lines.append(line)
            except (OSError, EOFError, zlib.error):
                pass
            file_latest: dict[str, Any] | None = None
            for raw_line in reversed(tail_lines):
                try:
                    rec = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("legs") is not None:
                    file_latest = rec
                    break
            if file_latest is not None:
                latest_rec = file_latest
                break
    if latest_rec is None:
        return {}
    snap_ts = int(latest_rec.get("ts") or 0)
    if snap_ts <= 0 or (now_s - snap_ts) > max_age_secs:
        return {}
    out: dict[str, Any] = {"_meta": {"ts": snap_ts}}
    for leg in latest_rec.get("legs") or []:
        if not isinstance(leg, Mapping):
            continue
        sym = str(leg.get("s") or "")
        venue = str(leg.get("v") or "")
        if not sym or not venue:
            continue
        bid = _safe_float(leg.get("b"))
        ask = _safe_float(leg.get("a"))
        mp = _safe_float(leg.get("mp"))
        mid = 0.5 * (bid + ask) if (bid and ask and bid > 0 and ask >= bid) else mp
        out.setdefault(sym, {})[venue] = {
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "mark_price": mp,
            "r8_bps_h": _safe_float(leg.get("r8")),
            "r24_bps_h": _safe_float(leg.get("r24")),
            "current_rate_bps_h": _safe_float(leg.get("cr")),
            "fetched_ts": snap_ts,
        }
    return out


def _extract_leg_mid(leg: Mapping[str, Any] | None) -> float | None:
    if not isinstance(leg, Mapping):
        return None
    bid = _safe_float(leg.get("bid"))
    ask = _safe_float(leg.get("ask"))
    if bid is not None and ask is not None and bid > 0 and ask >= bid:
        return 0.5 * (bid + ask)
    mid = _safe_float(leg.get("mid"))
    if mid is not None and mid > 0:
        return mid
    mp = _safe_float(leg.get("mark_price"))
    return mp if (mp is not None and mp > 0) else None


def _extract_leg_rate(leg: Mapping[str, Any] | None) -> float | None:
    if not isinstance(leg, Mapping):
        return None
    cr = _safe_float(leg.get("current_rate_bps_h"))
    if cr is not None:
        return cr
    return _safe_float(leg.get("r8_bps_h"))


def _compute_basis_bps(long_px: float | None, short_px: float | None) -> float | None:
    if long_px is None or short_px is None or long_px <= 0 or short_px <= 0:
        return None
    mid = 0.5 * (long_px + short_px)
    return ((short_px - long_px) / mid) * 1e4 if mid > 0 else None


def render_open_email(
    *,
    pos: Mapping[str, Any],
    orders: Sequence[Mapping[str, Any]],
    created_payload: Mapping[str, Any] | None = None,
    plan: CarryPlan | None = None,
    market_snapshot: Mapping[str, Any] | None = None,
    now_s: int | None = None,
) -> tuple[str, str]:
    """Render real-time OPEN position confirmation email (subject, body)."""
    pid = str(pos["position_id"])
    sym = str(pos["symbol"])
    lv = str(pos["long_venue"])
    sv = str(pos["short_venue"])
    opened_ts = int(pos.get("opened_ts") or 0)
    vwaps = _calc_leg_vwaps(orders, iid_long=str(pos["iid_long"]), iid_short=str(pos["iid_short"]))

    qty_l = vwaps["open_long_qty"] if vwaps["open_long_qty"] > 0 else _safe_dec(pos.get("long_base_qty"))
    qty_s = vwaps["open_short_qty"] if vwaps["open_short_qty"] > 0 else _safe_dec(pos.get("short_base_qty"))
    px_l = vwaps["open_long_vwap"] if vwaps["open_long_vwap"] is not None else _safe_float(pos.get("entry_l"))
    px_s = vwaps["open_short_vwap"] if vwaps["open_short_vwap"] is not None else _safe_float(pos.get("entry_s"))

    locked_basis = _compute_basis_bps(px_l, px_s)
    if locked_basis is None:
        locked_basis = _safe_float(pos.get("entry_basis_bps"))

    ctx = created_payload or {}
    signal_basis = _safe_float(ctx.get("signal_basis_bps"))
    if signal_basis is None:
        signal_basis = _safe_float(pos.get("entry_basis_bps"))
    basis_diff = (locked_basis - signal_basis) if (locked_basis is not None and signal_basis is not None) else None

    c8 = _safe_float(ctx.get("c8_bps_h"))
    c24 = _safe_float(ctx.get("c24_bps_h"))
    live_c = _safe_float(ctx.get("live_carry_bps_h"))
    sym_snap = (market_snapshot or {}).get(sym, {}) if isinstance(market_snapshot, Mapping) else {}
    ref_now = int(now_s) if now_s is not None else int(time.time())
    max_age = _max_snapshot_age_secs(plan)
    snap_meta_ts = _extract_snap_meta_ts(market_snapshot)
    leg_l_snap = _fresh_leg_snap(
        sym_snap.get(lv) if isinstance(sym_snap, Mapping) else None,
        now_s=ref_now,
        max_age_secs=max_age,
        fallback_ts=snap_meta_ts,
    )
    leg_s_snap = _fresh_leg_snap(
        sym_snap.get(sv) if isinstance(sym_snap, Mapping) else None,
        now_s=ref_now,
        max_age_secs=max_age,
        fallback_ts=snap_meta_ts,
    )
    if isinstance(leg_l_snap, Mapping) and isinstance(leg_s_snap, Mapping):
        if c8 is None:
            r8_l, r8_s = _safe_float(leg_l_snap.get("r8_bps_h")), _safe_float(leg_s_snap.get("r8_bps_h"))
            if r8_l is not None and r8_s is not None:
                c8 = r8_s - r8_l
        if c24 is None:
            r24_l, r24_s = _safe_float(leg_l_snap.get("r24_bps_h")), _safe_float(leg_s_snap.get("r24_bps_h"))
            if r24_l is not None and r24_s is not None:
                c24 = r24_s - r24_l
        if live_c is None:
            rl, rs = _extract_leg_rate(leg_l_snap), _extract_leg_rate(leg_s_snap)
            if rl is not None and rs is not None:
                live_c = rs - rl

    rt_cost_bps = _safe_float(ctx.get("rt_cost_bps"))
    if rt_cost_bps is None and plan is not None:
        try:
            rt_cost_bps = float(plan.policy.fee_pair_rt_bps(lv, sv))
        except Exception:
            rt_cost_bps = None

    ref_carry = live_c if (live_c is not None and live_c > 0) else (c8 if (c8 is not None and c8 > 0) else None)
    payback_h: float | None = (rt_cost_bps / ref_carry) if (rt_cost_bps is not None and ref_carry is not None and ref_carry > 0) else None
    entry_tax_bps = _safe_float(ctx.get("entry_tax_bps"))

    notional_l = (float(qty_l) * px_l) if px_l is not None else None
    notional_s = (float(qty_s) * px_s) if px_s is not None else None

    subject = f"OPEN {sym} {lv}->{sv}"
    lines = [
        f"Position OPEN: {sym} ({lv} -> {sv})",
        f"Position ID: {pid}",
        f"Opened UTC: {_fmt_utc(opened_ts)}",
        "",
        "Legs & Fill VWAP:",
        f"  Long  {lv:<8} qty={qty_l}  vwap={_fmt_opt_float(px_l, '{:.6f}')}  notional={_fmt_opt_float(notional_l, '{:.2f}', ' USD')}",
        f"  Short {sv:<8} qty={qty_s}  vwap={_fmt_opt_float(px_s, '{:.6f}')}  notional={_fmt_opt_float(notional_s, '{:.2f}', ' USD')}",
        "",
        "Basis & Carry Snapshot:",
        (
            f"  Locked Entry Basis: {_fmt_opt_float(locked_basis, '{:+.2f}', ' bps')} "
            f"(Signal Expected: {_fmt_opt_float(signal_basis, '{:+.2f}', ' bps')}, "
            f"Diff: {_fmt_opt_float(basis_diff, '{:+.2f}', ' bps')})"
        ),
        (
            f"  Carry (bps/h): c8={_fmt_opt_float(c8, '{:+.3f}')}  "
            f"c24={_fmt_opt_float(c24, '{:+.3f}')}  live_carry={_fmt_opt_float(live_c, '{:+.3f}')}"
        ),
        (
            f"  Est. Fee Payback: {_fmt_opt_float(payback_h, '{:.1f}', 'h')} "
            f"(RT cost={_fmt_opt_float(rt_cost_bps, '{:.2f}', ' bps')}, ref carry={_fmt_opt_float(ref_carry, '{:+.3f}', ' bps/h')})"
        ),
    ]
    if entry_tax_bps is not None and entry_tax_bps > 0:
        lines.append(f"  First-Settle Entry Tax Est.: {entry_tax_bps:.2f} bps")
    return subject, "\n".join(lines)


def render_closed_email(
    *,
    pos: Mapping[str, Any],
    orders: Sequence[Mapping[str, Any]],
    daily_pnl_usd: Decimal | None = None,
) -> tuple[str, str]:
    """Render real-time CLOSED settlement email with 4-part Net PnL breakdown."""
    pid = str(pos["position_id"])
    sym = str(pos["symbol"])
    lv = str(pos["long_venue"])
    sv = str(pos["short_venue"])
    opened_ts = int(pos.get("opened_ts") or 0)
    closed_ts = int(pos.get("closed_ts") or 0)
    hold_hours = ((closed_ts - opened_ts) / 3600.0) if (closed_ts >= opened_ts > 0) else 0.0
    reason = str(pos.get("close_reason") or "unknown")

    price_pnl = _safe_dec(pos.get("price_pnl_usd")).quantize(_PNL_QUANT)
    funding_pnl = _safe_dec(pos.get("funding_pnl_usd")).quantize(_PNL_QUANT)
    fee_usd = _safe_dec(pos.get("fee_usd")).quantize(_PNL_QUANT)
    net_pnl = (price_pnl + funding_pnl - fee_usd).quantize(_PNL_QUANT)
    recorded_net = _safe_dec(pos.get("realized_pnl_usd")).quantize(_PNL_QUANT)
    if price_pnl == 0 and funding_pnl == 0 and fee_usd == 0 and recorded_net != 0:
        net_pnl = recorded_net

    vwaps = _calc_leg_vwaps(orders, iid_long=str(pos["iid_long"]), iid_short=str(pos["iid_short"]))
    open_l = vwaps["open_long_vwap"] if vwaps["open_long_vwap"] is not None else _safe_float(pos.get("entry_l"))
    open_s = vwaps["open_short_vwap"] if vwaps["open_short_vwap"] is not None else _safe_float(pos.get("entry_s"))

    subject = f"CLOSED {sym} {lv}->{sv} ({net_pnl:+} USD | {reason})"
    lines = [
        f"Position CLOSED: {sym} ({lv} -> {sv})",
        f"Position ID: {pid}",
        f"Close Trigger Reason: {reason}",
        f"Opened UTC: {_fmt_utc(opened_ts)}",
        f"Closed UTC: {_fmt_utc(closed_ts)}",
        f"Hold Duration: {hold_hours:.2f}h",
        "",
        "4-Part Net PnL Breakdown (USD):",
        f"  price_pnl_usd ({price_pnl:+}) + funding_pnl_usd ({funding_pnl:+}) - fee_usd ({fee_usd}) = net_pnl_usd ({net_pnl:+})",
        "",
        "Execution Prices:",
        f"  Long  {lv:<8} open={_fmt_opt_float(open_l, '{:.6f}')}  close={_fmt_opt_float(vwaps['close_long_vwap'], '{:.6f}')} (qty={vwaps['close_long_qty']})",
        f"  Short {sv:<8} open={_fmt_opt_float(open_s, '{:.6f}')}  close={_fmt_opt_float(vwaps['close_short_vwap'], '{:.6f}')} (qty={vwaps['close_short_qty']})",
    ]
    if daily_pnl_usd is not None:
        lines.append(f"  Day Realized PnL ({_utc_day(closed_ts or int(time.time()))} UTC): {daily_pnl_usd.quantize(_PNL_QUANT):+} USD")
    return subject, "\n".join(lines)


def render_risk_alert_email(
    *,
    severity: str,
    alert_type: str,
    title: str,
    ts_s: int,
    details: str,
    halts: Mapping[str, str] | None = None,
    open_positions_count: int = 0,
    seq: int | None = None,
    action_hint: str | None = None,
) -> tuple[str, str]:
    """Render high-priority risk/operational alert email."""
    sev = severity.upper()
    subject = f"[ALERT][{sev}] {title}"
    halt_text = ", ".join(f"{k}={v}" for k, v in sorted((halts or {}).items())) or "NONE"
    lines = [
        f"Risk Alert [{sev}]: {title}",
        f"Alert Type: {alert_type}",
        f"Timestamp UTC: {_fmt_utc(ts_s)}",
        f"Event Seq: {seq if seq is not None else '-'}",
        f"Details: {sanitize_error(details, max_length=500)}",
        "",
        f"System State: active_positions={open_positions_count} | active_halts={halt_text}",
    ]
    if action_hint:
        lines.append(f"Recommended Action: {action_hint}")
    return subject, "\n".join(lines)


def _read_equity_snapshots(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "equity_snapshots" not in tables:
        return []
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(equity_snapshots)").fetchall()}
    if "venue" not in cols:
        return []
    if "ts_s" in cols and "ts" in cols:
        ts_expr = "COALESCE(ts_s, ts)"
    elif "ts_s" in cols:
        ts_expr = "ts_s"
    elif "ts" in cols:
        ts_expr = "ts"
    elif "recorded_ts" in cols:
        ts_expr = "recorded_ts"
    else:
        ts_expr = "rowid"
    rows = conn.execute(f"SELECT *, {ts_expr} AS _eff_ts FROM equity_snapshots ORDER BY {ts_expr} DESC, rowid DESC").fetchall()
    latest_by_venue: dict[str, dict[str, Any]] = {}
    for row in rows:
        venue = str(row["venue"]).upper()
        if venue in latest_by_venue:
            continue
        rec = {k: row[k] for k in row.keys() if k != "_eff_ts"}
        rec["venue"] = venue
        if ts_expr != "rowid":
            rec["ts_s"] = int(row["_eff_ts"] or 0)
        wb_raw = rec.get("wallet_balance_usd")
        if wb_raw is None or (isinstance(wb_raw, str) and wb_raw.strip() == ""):
            rec["wallet_balance_usd"] = rec.get("equity_usd")
        latest_by_venue[venue] = rec
    return [latest_by_venue[v] for v in sorted(latest_by_venue)]


def _read_equity_curve_summary(
    conn: sqlite3.Connection | None,
    *,
    now_s: int,
    latest_rows: Sequence[Mapping[str, Any]],
    allow_db_history: bool = True,
) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "total_wallet_balance_usd": None,
        "total_equity_usd": None,
        "total_available_margin_usd": None,
        "equity_delta_usd": None,
        "equity_delta_pct": None,
        "delta_kind": None,
        "baseline_ts_s": None,
        "venue_count": 0,
        "delta_venue_count": 0,
        "delta_venues": [],
        "delta_partial": False,
    }
    if not latest_rows:
        return empty
    latest_by_venue: dict[str, Mapping[str, Any]] = {}
    for row in latest_rows:
        venue = str(row.get("venue") or "").upper()
        if venue:
            latest_by_venue[venue] = row
    if not latest_by_venue:
        return empty

    tot_eq = Decimal("0")
    tot_wb = Decimal("0")
    tot_avail = Decimal("0")
    latest_ts_by_venue: dict[str, int] = {}
    for venue, row in latest_by_venue.items():
        eq = _safe_dec(row.get("equity_usd"))
        wb_raw = row.get("wallet_balance_usd")
        wb = _safe_dec(wb_raw, default=eq) if (wb_raw is not None and str(wb_raw).strip() != "") else eq
        avail = _safe_dec(row.get("available_margin_usd"))
        tot_eq += eq
        tot_wb += wb
        tot_avail += avail
        raw_ts = row.get("ts_s", row.get("ts"))
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                latest_ts_by_venue[venue] = int(raw_ts)
            except (TypeError, ValueError):
                pass

    equity_delta_usd: str | None = None
    equity_delta_pct: float | None = None
    delta_kind: str | None = None
    baseline_ts_s: int | None = None
    delta_venues: list[str] = []

    if allow_db_history and conn is not None:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "equity_snapshots" in tables:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(equity_snapshots)").fetchall()}
            if "venue" in cols and "equity_usd" in cols:
                if "ts_s" in cols and "ts" in cols:
                    ts_expr = "COALESCE(ts_s, ts)"
                elif "ts_s" in cols:
                    ts_expr = "ts_s"
                elif "ts" in cols:
                    ts_expr = "ts"
                elif "recorded_ts" in cols:
                    ts_expr = "recorded_ts"
                else:
                    ts_expr = None
                if ts_expr is not None:
                    hist_rows = conn.execute(
                        f"SELECT venue, equity_usd, {ts_expr} AS _eff_ts FROM equity_snapshots "
                        f"ORDER BY {ts_expr} ASC, rowid ASC"
                    ).fetchall()
                    prev_day_cutoff = int(now_s) - 86400
                    prev_day_by_v: dict[str, tuple[int, Decimal]] = {}
                    earliest_by_v: dict[str, tuple[int, Decimal]] = {}
                    for r in hist_rows:
                        v = str(r["venue"]).upper()
                        if v not in latest_ts_by_venue:
                            continue
                        ts_val = int(r["_eff_ts"] or 0)
                        if ts_val <= 0 or ts_val >= latest_ts_by_venue[v]:
                            continue
                        eq_val = _safe_dec(r["equity_usd"])
                        if v not in earliest_by_v:
                            earliest_by_v[v] = (ts_val, eq_val)
                        if ts_val <= prev_day_cutoff:
                            prev_day_by_v[v] = (ts_val, eq_val)

                    common_prev = [v for v in latest_by_venue if v in prev_day_by_v]
                    common_base = [v for v in latest_by_venue if v in earliest_by_v]
                    total_v = len(latest_by_venue)
                    chosen_common: list[str] = []
                    chosen_map: dict[str, tuple[int, Decimal]] = {}
                    if len(common_prev) == total_v:
                        delta_kind = "prev_day"
                        chosen_common = common_prev
                        chosen_map = prev_day_by_v
                        baseline_ts_s = max(prev_day_by_v[v][0] for v in chosen_common)
                    elif len(common_base) == total_v:
                        delta_kind = "baseline"
                        chosen_common = common_base
                        chosen_map = earliest_by_v
                        baseline_ts_s = min(earliest_by_v[v][0] for v in chosen_common)
                    elif common_prev:
                        delta_kind = "prev_day"
                        chosen_common = common_prev
                        chosen_map = prev_day_by_v
                        baseline_ts_s = max(prev_day_by_v[v][0] for v in chosen_common)
                    elif common_base:
                        delta_kind = "baseline"
                        chosen_common = common_base
                        chosen_map = earliest_by_v
                        baseline_ts_s = min(earliest_by_v[v][0] for v in chosen_common)

                    if chosen_common:
                        delta_venues = sorted(chosen_common)
                        latest_common = sum(
                            (_safe_dec(latest_by_venue[v].get("equity_usd")) for v in chosen_common),
                            Decimal("0"),
                        )
                        base_common = sum((chosen_map[v][1] for v in chosen_common), Decimal("0"))
                        delta_dec = (latest_common - base_common).quantize(_PNL_QUANT)
                        equity_delta_usd = str(delta_dec)
                        if base_common > Decimal("0"):
                            equity_delta_pct = round(float((delta_dec / base_common) * Decimal("100")), 2)

    return {
        "total_wallet_balance_usd": str(tot_wb.quantize(_PNL_QUANT)),
        "total_equity_usd": str(tot_eq.quantize(_PNL_QUANT)),
        "total_available_margin_usd": str(tot_avail.quantize(_PNL_QUANT)),
        "equity_delta_usd": equity_delta_usd,
        "equity_delta_pct": equity_delta_pct,
        "delta_kind": delta_kind,
        "baseline_ts_s": baseline_ts_s,
        "venue_count": len(latest_by_venue),
        "delta_venue_count": len(delta_venues),
        "delta_venues": delta_venues,
        "delta_partial": bool(delta_venues) and len(delta_venues) < len(latest_by_venue),
    }


def _compute_rebalance_hints(
    venue_margins: Sequence[Mapping[str, Any]],
    *,
    leg_notional_usd: float,
) -> list[str]:
    if not venue_margins:
        return []
    tight: list[tuple[str, float, float, float | None]] = []
    idle: list[tuple[str, float, float]] = []
    has_depleted = False
    for vm in venue_margins:
        venue = str(vm.get("venue") or "").upper()
        eq = _safe_float(vm.get("equity_usd"))
        avail = _safe_float(vm.get("available_margin_usd"))
        mratio = _safe_float(vm.get("margin_ratio"))
        if not venue or eq is None or avail is None:
            continue
        if eq <= 0 or avail <= 0:
            has_depleted = True
            tight.append((venue, avail, eq, mratio))
            continue
        avail_ratio = avail / eq
        if avail_ratio < 0.25 or avail < leg_notional_usd or (mratio is not None and mratio >= 0.70):
            tight.append((venue, avail, eq, mratio))
        elif avail_ratio >= 0.50 and avail >= max(2.0 * leg_notional_usd, 100.0):
            idle.append((venue, avail, eq))

    if len(venue_margins) < 2 and not has_depleted:
        return []

    hints: list[str] = []
    for t_venue, t_avail, t_eq, t_mr in tight:
        mr_str = f", margin_ratio={t_mr:.1%}" if t_mr is not None else ""
        best_idle = max(idle, key=lambda item: item[1], default=None) if len(venue_margins) >= 2 else None
        if t_eq <= 0 or t_avail <= 0:
            need = max(0.0, (1.5 * leg_notional_usd) - max(0.0, t_avail))
            if best_idle is not None:
                i_venue, i_avail, _ = best_idle
                transfer = min(need, max(0.0, i_avail - max(leg_notional_usd, 50.0)))
                if transfer >= 10.0:
                    hints.append(
                        f"CRITICAL: {t_venue} collateral depleted (equity=${t_eq:.2f}, avail=${t_avail:.2f}{mr_str}); "
                        f"consider transferring ~${transfer:.0f} USDT from idle {i_venue} (avail=${i_avail:.2f})."
                    )
                    continue
            hints.append(
                f"CRITICAL: {t_venue} collateral depleted (equity=${t_eq:.2f}, avail=${t_avail:.2f}{mr_str}); review collateral immediately."
            )
            continue
        target_avail = max(0.35 * t_eq, 1.5 * leg_notional_usd)
        need = max(0.0, target_avail - t_avail)
        if best_idle is not None:
            i_venue, i_avail, _ = best_idle
            transfer = min(need, max(0.0, i_avail - max(leg_notional_usd, 50.0)))
            if transfer >= 10.0:
                hints.append(
                    f"Rebalance hint: {t_venue} tight (avail=${t_avail:.2f}/{t_eq:.2f}{mr_str}); "
                    f"consider transferring ~${transfer:.0f} USDT from idle {i_venue} (avail=${i_avail:.2f})."
                )
                continue
        hints.append(
            f"Margin warning: {t_venue} available margin low (${t_avail:.2f}/{t_eq:.2f}{mr_str}); review collateral."
        )
    return hints


def build_daily_report_data(
    state_path: Path,
    *,
    plan: CarryPlan | None = None,
    now_s: int | None = None,
    market_snapshot: Mapping[str, Any] | None = None,
    venue_margins: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble structured daily PnL, route win-rates, open MTM, and risk warnings read-only."""
    ts_now = int(time.time()) if now_s is None else int(now_s)
    dt_now = datetime.fromtimestamp(ts_now, tz=timezone.utc)
    today_day = dt_now.strftime("%Y-%m-%d")
    yesterday_day = (dt_now.date() - timedelta(days=1)).strftime("%Y-%m-%d")

    review_rep = load_review_report(state_path, plan=plan, now_s=ts_now)
    conn = _open_readonly_sqlite(state_path)
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        orders_by_pid: dict[str, list[dict[str, Any]]] = {}
        if "orders" in tables:
            for r in conn.execute("SELECT * FROM orders").fetchall():
                orders_by_pid.setdefault(str(r["position_id"]), []).append(dict(r))
        pos_by_pid: dict[str, dict[str, Any]] = {}
        if "positions" in tables:
            for r in conn.execute("SELECT * FROM positions").fetchall():
                pos_by_pid[str(r["position_id"])] = dict(r)
        equity_rows = list(venue_margins) if venue_margins is not None else _read_equity_snapshots(conn)
        equity_summary = _read_equity_curve_summary(
            conn,
            now_s=ts_now,
            latest_rows=equity_rows,
            allow_db_history=(venue_margins is None),
        )
    finally:
        conn.close()

    max_age = _max_snapshot_age_secs(plan)
    snap = dict(market_snapshot) if market_snapshot is not None else {}
    if not snap and plan is not None and plan.runtime.record_dir is not None:
        snap = _load_latest_recorded_market_snapshot(plan.runtime.record_dir, now_s=ts_now, max_age_secs=max_age)
    snap_meta_ts = _extract_snap_meta_ts(snap)

    risk: CarryRiskPolicy = plan.risk if plan is not None else CarryRiskPolicy()
    basis_stop_bps = float(risk.basis_stop_bps)
    inv_stop_bps_h = float(risk.carry_inversion_stop_bps_h)
    guard_pct = float(risk.soft_margin_guard_pct if risk.soft_margin_guard_pct > 0 else risk.margin_guard_pct)
    guard_label = "soft_margin_guard" if risk.soft_margin_guard_pct > 0 else "margin_guard"

    cum_price = Decimal("0")
    cum_funding = Decimal("0")
    cum_fee = Decimal("0")
    cum_net = Decimal("0")
    cum_closed = 0
    cum_wins = 0

    y_price = Decimal("0")
    y_funding = Decimal("0")
    y_fee = Decimal("0")
    y_net = Decimal("0")
    y_closed = 0
    y_wins = 0

    route_agg: dict[str, dict[str, Any]] = {}
    open_positions: list[dict[str, Any]] = []
    venue_used_notional: dict[str, float] = {}

    for p in review_rep["positions"]:
        pid = str(p["position_id"])
        status = str(p["status"])
        orders = orders_by_pid.get(pid, [])
        raw_pos = pos_by_pid.get(pid, {})
        if status == "CLOSED":
            if _is_zero_fill_aborted_entry(p, orders):
                continue
            p_pnl = _safe_dec(p["price_pnl_usd"])
            f_pnl = _safe_dec(p["funding_pnl_usd"])
            fee = _safe_dec(p["fee_usd"])
            net = _safe_dec(p["net_pnl_usd"])
            cum_price += p_pnl
            cum_funding += f_pnl
            cum_fee += fee
            cum_net += net
            cum_closed += 1
            is_win = net > Decimal("0")
            if is_win:
                cum_wins += 1

            closed_ts = p.get("closed_ts")
            closed_day = _utc_day(int(closed_ts)) if closed_ts is not None else None
            if closed_day == yesterday_day:
                y_price += p_pnl
                y_funding += f_pnl
                y_fee += fee
                y_net += net
                y_closed += 1
                if is_win:
                    y_wins += 1

            route = f"{p['long_venue']}->{p['short_venue']}"
            rag = route_agg.setdefault(
                route,
                {
                    "route": route,
                    "closed_count": 0,
                    "wins": 0,
                    "hold_hours_sum": 0.0,
                    "funding_pnl_usd": Decimal("0"),
                    "fee_usd": Decimal("0"),
                    "net_pnl_usd": Decimal("0"),
                },
            )
            rag["closed_count"] += 1
            if is_win:
                rag["wins"] += 1
            if p.get("hold_hours") is not None:
                rag["hold_hours_sum"] += float(p["hold_hours"])
            rag["funding_pnl_usd"] += f_pnl
            rag["fee_usd"] += fee
            rag["net_pnl_usd"] += net
        else:
            sym = str(p["symbol"])
            lv = str(p["long_venue"])
            sv = str(p["short_venue"])
            qty_l = _safe_dec(p["long_base_qty"])
            qty_s = _safe_dec(p["short_base_qty"])
            vwaps = _calc_leg_vwaps(
                orders,
                iid_long=str(raw_pos.get("iid_long") or ""),
                iid_short=str(raw_pos.get("iid_short") or ""),
            )
            fill_l = vwaps["open_long_vwap"]
            fill_s = vwaps["open_short_vwap"]
            stored_entry_l = _safe_float(raw_pos.get("entry_l"))
            stored_entry_s = _safe_float(raw_pos.get("entry_s"))
            cost_l = fill_l if fill_l is not None else (stored_entry_l or 0.0)
            cost_s = fill_s if fill_s is not None else (stored_entry_s or 0.0)
            # Keep fill VWAPs for MTM/notional; align risk headroom with CarryStrategy stored entry anchors.
            risk_entry_l = stored_entry_l if (stored_entry_l is not None and stored_entry_l > 0) else cost_l
            risk_entry_s = stored_entry_s if (stored_entry_s is not None and stored_entry_s > 0) else cost_s
            stored_basis = _safe_float(raw_pos.get("entry_basis_bps"))
            entry_basis = stored_basis if stored_basis is not None else float(p["entry_basis_bps"])
            hold_h = round(max(0, ts_now - int(p["opened_ts"])) / 3600.0, 2)

            venue_used_notional[lv] = venue_used_notional.get(lv, 0.0) + float(qty_l) * cost_l
            venue_used_notional[sv] = venue_used_notional.get(sv, 0.0) + float(qty_s) * cost_s

            sym_snap = snap.get(sym, {}) if isinstance(snap, Mapping) else {}
            leg_l_snap = _fresh_leg_snap(
                sym_snap.get(lv) if isinstance(sym_snap, Mapping) else None,
                now_s=ts_now,
                max_age_secs=max_age,
                fallback_ts=snap_meta_ts,
            )
            leg_s_snap = _fresh_leg_snap(
                sym_snap.get(sv) if isinstance(sym_snap, Mapping) else None,
                now_s=ts_now,
                max_age_secs=max_age,
                fallback_ts=snap_meta_ts,
            )
            mid_l = _extract_leg_mid(leg_l_snap)
            mid_s = _extract_leg_mid(leg_s_snap)

            mtm_price_pnl: Decimal | None = None
            if mid_l is not None and mid_s is not None and cost_l > 0 and cost_s > 0:
                mtm_price_pnl = (
                    qty_l * Decimal(str(mid_l - cost_l)) + qty_s * Decimal(str(cost_s - mid_s))
                ).quantize(_PNL_QUANT)
            accrued_funding = _safe_dec(p["funding_pnl_usd"]).quantize(_PNL_QUANT)
            fee = _safe_dec(p["fee_usd"]).quantize(_PNL_QUANT)
            mtm_net = (
                (mtm_price_pnl + accrued_funding - fee).quantize(_PNL_QUANT)
                if mtm_price_pnl is not None
                else None
            )

            basis_now = _compute_basis_bps(mid_l, mid_s)
            basis_headroom = (basis_stop_bps - (basis_now - entry_basis)) if basis_now is not None else None
            c8 = None
            live_c = None
            if isinstance(leg_l_snap, Mapping) and isinstance(leg_s_snap, Mapping):
                r8_l, r8_s = _safe_float(leg_l_snap.get("r8_bps_h")), _safe_float(leg_s_snap.get("r8_bps_h"))
                if r8_l is not None and r8_s is not None:
                    c8 = r8_s - r8_l
                rl, rs = _extract_leg_rate(leg_l_snap), _extract_leg_rate(leg_s_snap)
                if rl is not None and rs is not None:
                    live_c = rs - rl

            inv_headroom = (live_c - (-inv_stop_bps_h)) if (inv_stop_bps_h > 0 and live_c is not None) else None
            adv_l_pct = ((risk_entry_l - mid_l) / risk_entry_l * 100.0) if (mid_l is not None and risk_entry_l > 0) else None
            adv_s_pct = ((mid_s - risk_entry_s) / risk_entry_s * 100.0) if (mid_s is not None and risk_entry_s > 0) else None
            worst_adv_pct: float | None = None
            if adv_l_pct is not None and adv_s_pct is not None:
                worst_adv_pct = max(0.0, adv_l_pct, adv_s_pct)
            elif adv_l_pct is not None:
                worst_adv_pct = max(0.0, adv_l_pct)
            elif adv_s_pct is not None:
                worst_adv_pct = max(0.0, adv_s_pct)
            margin_headroom_pct = (guard_pct - worst_adv_pct) if worst_adv_pct is not None else None

            warnings: list[str] = []
            if basis_headroom is not None and basis_headroom <= 0.30 * basis_stop_bps:
                warnings.append(f"basis_stop headroom={basis_headroom:.1f}bps (limit={basis_stop_bps:.0f}bps)")
            if inv_stop_bps_h > 0 and live_c is not None:
                if live_c <= 0 or (inv_headroom is not None and inv_headroom <= 0.30 * inv_stop_bps_h):
                    warnings.append(f"carry_inversion live_carry={live_c:+.2f}bps/h headroom={inv_headroom:.2f}bps/h")
            if margin_headroom_pct is not None and margin_headroom_pct <= 0.30 * guard_pct:
                warnings.append(f"{guard_label} headroom={margin_headroom_pct:.2f}% (adv={worst_adv_pct:.2f}%)")

            open_positions.append(
                {
                    "position_id": pid,
                    "symbol": sym,
                    "route": f"{lv}->{sv}",
                    "status": status,
                    "hold_hours": hold_h,
                    "long_base_qty": str(qty_l),
                    "short_base_qty": str(qty_s),
                    "entry_basis_bps": entry_basis,
                    "basis_now_bps": basis_now,
                    "basis_headroom_bps": basis_headroom,
                    "c8_bps_h": c8,
                    "live_carry_bps_h": live_c,
                    "inv_headroom_bps_h": inv_headroom,
                    "margin_headroom_pct": margin_headroom_pct,
                    "guard_label": guard_label,
                    "mtm_price_pnl_usd": str(mtm_price_pnl) if mtm_price_pnl is not None else None,
                    "funding_pnl_usd": str(accrued_funding),
                    "fee_usd": str(fee),
                    "mtm_net_pnl_usd": str(mtm_net) if mtm_net is not None else None,
                    "warnings": warnings,
                }
            )

    y_stat_row = next((d for d in review_rep["daily_stats"] if d["utc_day"] == yesterday_day), None)
    y_unhedged = int(y_stat_row["consecutive_unhedged"]) if y_stat_row is not None else 0

    routes_summary: list[dict[str, Any]] = []
    for route_name in sorted(route_agg):
        r = route_agg[route_name]
        cnt = r["closed_count"]
        routes_summary.append(
            {
                "route": route_name,
                "closed_count": cnt,
                "wins": r["wins"],
                "win_rate_pct": round((r["wins"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "avg_hold_hours": round(r["hold_hours_sum"] / cnt, 2) if cnt > 0 else 0.0,
                "funding_pnl_usd": str(r["funding_pnl_usd"].quantize(_PNL_QUANT)),
                "fee_usd": str(r["fee_usd"].quantize(_PNL_QUANT)),
                "net_pnl_usd": str(r["net_pnl_usd"].quantize(_PNL_QUANT)),
            }
        )

    rebalance_hints = _compute_rebalance_hints(equity_rows, leg_notional_usd=float(risk.leg_notional_usd))
    venues = list(plan.venues) if plan is not None else sorted(venue_used_notional)

    return {
        "generated_ts": ts_now,
        "report_utc_day": yesterday_day,
        "today_utc_day": today_day,
        "halts": review_rep["halts"],
        "yesterday": {
            "utc_day": yesterday_day,
            "closed_count": y_closed,
            "wins": y_wins,
            "win_rate_pct": round((y_wins / y_closed) * 100.0, 1) if y_closed > 0 else 0.0,
            "price_pnl_usd": str(y_price.quantize(_PNL_QUANT)),
            "funding_pnl_usd": str(y_funding.quantize(_PNL_QUANT)),
            "fee_usd": str(y_fee.quantize(_PNL_QUANT)),
            "net_pnl_usd": str(y_net.quantize(_PNL_QUANT)),
            "consecutive_unhedged": y_unhedged,
        },
        "cumulative": {
            "closed_count": cum_closed,
            "wins": cum_wins,
            "win_rate_pct": round((cum_wins / cum_closed) * 100.0, 1) if cum_closed > 0 else 0.0,
            "price_pnl_usd": str(cum_price.quantize(_PNL_QUANT)),
            "funding_pnl_usd": str(cum_funding.quantize(_PNL_QUANT)),
            "fee_usd": str(cum_fee.quantize(_PNL_QUANT)),
            "net_pnl_usd": str(cum_net.quantize(_PNL_QUANT)),
        },
        "routes": routes_summary,
        "open_positions": open_positions,
        "venues": venues,
        "venue_used_notional_usd": {v: round(venue_used_notional.get(v, 0.0), 2) for v in venues},
        "max_venue_notional_usd": float(risk.max_venue_notional_usd),
        "venue_margins": equity_rows,
        "equity_summary": equity_summary,
        "rebalance_hints": rebalance_hints,
    }


def render_daily_report_email(report: Mapping[str, Any]) -> tuple[str, str]:
    """Render daily portfolio PnL, open MTM, risk warnings, and venue margin email."""
    y = report["yesterday"]
    c = report["cumulative"]
    open_list = report["open_positions"]
    halts = report.get("halts") or {}
    halt_str = ", ".join(f"{k}={v}" for k, v in sorted(halts.items())) if halts else "NONE"

    y_net = _safe_dec(y["net_pnl_usd"]).quantize(_PNL_QUANT)
    c_net = _safe_dec(c["net_pnl_usd"]).quantize(_PNL_QUANT)
    subject = (
        f"Daily Report {report['report_utc_day']} | "
        f"Yesterday {y_net:+} USD | Cum {c_net:+} USD | Open {len(open_list)}"
    )

    lines = [
        f"Carry Daily Portfolio & Risk Report ({report['report_utc_day']} UTC)",
        f"Generated UTC: {_fmt_utc(int(report['generated_ts']))} | Halts: {halt_str}",
        "",
        "1. Realized PnL Summary:",
        (
            f"  Yesterday ({y['utc_day']}): closed={y['closed_count']} win_rate={y['win_rate_pct']:.1f}% | "
            f"price={y['price_pnl_usd']} funding={y['funding_pnl_usd']} fee=-{y['fee_usd']} "
            f"net={y_net:+} USD | unhedged_streak={y['consecutive_unhedged']}"
        ),
        (
            f"  Cumulative: closed={c['closed_count']} win_rate={c['win_rate_pct']:.1f}% | "
            f"price={c['price_pnl_usd']} funding={c['funding_pnl_usd']} fee=-{c['fee_usd']} "
            f"net={c_net:+} USD"
        ),
        "",
        "2. Per-Route Win Rate Summary:",
    ]
    routes = report.get("routes") or []
    if not routes:
        lines.append("  No closed positions recorded.")
    else:
        for r in routes:
            lines.append(
                f"  {r['route']:<14} closed={r['closed_count']} wins={r['wins']} ({r['win_rate_pct']:.1f}%) "
                f"avg_hold={r['avg_hold_hours']:.2f}h funding={r['funding_pnl_usd']} "
                f"fee=-{r['fee_usd']} net={_safe_dec(r['net_pnl_usd']):+}"
            )

    lines.extend(["", f"3. Open Positions & Risk Warnings ({len(open_list)} active):"])
    if not open_list:
        lines.append("  No open positions.")
    else:
        for p in open_list:
            mtm_str = p["mtm_net_pnl_usd"] if p["mtm_net_pnl_usd"] is not None else "N/A (no quote)"
            mtm_px_str = p["mtm_price_pnl_usd"] if p["mtm_price_pnl_usd"] is not None else "N/A"
            lines.append(
                f"  {p['symbol']} {p['route']} [{p['status']}] hold={p['hold_hours']:.2f}h "
                f"basis={p['entry_basis_bps']:+.1f}->{_fmt_opt_float(p['basis_now_bps'], '{:+.1f}')}bps | "
                f"c8={_fmt_opt_float(p['c8_bps_h'], '{:+.2f}')} live_c={_fmt_opt_float(p['live_carry_bps_h'], '{:+.2f}')} | "
                f"MTM net={mtm_str} (px={mtm_px_str} fund={p['funding_pnl_usd']} fee=-{p['fee_usd']})"
            )
            lines.append(
                f"    Safety Margins: basis_stop_rem={_fmt_opt_float(p['basis_headroom_bps'], '{:.1f}', 'bps')} | "
                f"inv_rem={_fmt_opt_float(p['inv_headroom_bps_h'], '{:.2f}', 'bps/h')} | "
                f"{p['guard_label']}_rem={_fmt_opt_float(p['margin_headroom_pct'], '{:.2f}', '%')}"
            )
            for warn in p.get("warnings") or []:
                lines.append(f"    [WARN] {p['symbol']} ({p['position_id']}): {warn}")

    lines.extend(["", "4. Venue Exposure, Margin Watermark & Rebalance Hints:"])
    used_map = report.get("venue_used_notional_usd") or {}
    cap_v = float(report.get("max_venue_notional_usd") or 0.0)
    if used_map:
        usage_parts = [f"{v}=${used_map[v]:.0f}/${cap_v:.0f}" for v in sorted(used_map)]
        lines.append(f"  Active Notional Exposure: {', '.join(usage_parts)}")

    margins = report.get("venue_margins") or []
    eq_sum = report.get("equity_summary") or {}
    if not margins:
        lines.append("  Account Equity / Available Margin: no equity snapshots recorded yet (paper mode or awaiting first poll).")
    else:
        tot_eq_f = _safe_float(eq_sum.get("total_equity_usd"))
        tot_wb_f = _safe_float(eq_sum.get("total_wallet_balance_usd"))
        tot_av_f = _safe_float(eq_sum.get("total_available_margin_usd"))
        if tot_eq_f is None:
            tot_eq_f = sum(_safe_float(vm.get("equity_usd")) or 0.0 for vm in margins)
            tot_wb_f = sum(
                (
                    _wb_opt
                    if (_wb_opt := _safe_float(vm.get("wallet_balance_usd"))) is not None
                    else _safe_float(vm.get("equity_usd"))
                )
                or 0.0
                for vm in margins
            )
            tot_av_f = sum(_safe_float(vm.get("available_margin_usd")) or 0.0 for vm in margins)
        delta_s = ""
        if eq_sum.get("equity_delta_usd") is not None:
            d_usd = _safe_dec(eq_sum["equity_delta_usd"]).quantize(_PNL_QUANT)
            d_kind = eq_sum.get("delta_kind") or "baseline"
            d_pct = eq_sum.get("equity_delta_pct")
            pct_part = f" ({d_pct:+.2f}%)" if d_pct is not None else ""
            v_cnt = int(eq_sum.get("venue_count") or len(margins))
            dv_raw = eq_sum.get("delta_venue_count")
            dv_cnt = int(dv_raw) if dv_raw is not None else v_cnt
            cov_part = f" ({dv_cnt}/{v_cnt} venues)" if v_cnt > 0 and dv_cnt < v_cnt else ""
            delta_s = f" | delta vs {d_kind}={d_usd:+} USD{pct_part}{cov_part}"
        lines.append(
            f"  Total Equity: ${tot_eq_f:.2f} (wallet=${(tot_wb_f if tot_wb_f is not None else tot_eq_f):.2f}, "
            f"avail_margin=${(tot_av_f if tot_av_f is not None else 0.0):.2f}{delta_s})"
        )
        for vm in margins:
            venue = str(vm.get("venue") or "?")
            eq = _safe_float(vm.get("equity_usd"))
            wb_opt = _safe_float(vm.get("wallet_balance_usd"))
            wb = wb_opt if wb_opt is not None else eq
            avail = _safe_float(vm.get("available_margin_usd"))
            mratio = _safe_float(vm.get("margin_ratio"))
            mr_s = f"{mratio:.1%}" if mratio is not None else "N/A"
            wb_part = f"wallet={_fmt_opt_float(wb, '${:.2f}')} " if wb is not None else ""
            lines.append(
                f"  {venue:<8} {wb_part}equity={_fmt_opt_float(eq, '${:.2f}')} "
                f"avail_margin={_fmt_opt_float(avail, '${:.2f}')} margin_ratio={mr_s}"
            )
    for hint in report.get("rebalance_hints") or []:
        lines.append(f"  [REBALANCE] {hint}")
    return subject, "\n".join(lines)


@dataclass(frozen=True)
class PollSummary:
    processed_events: int = 0
    emails_sent: int = 0
    throttled: int = 0
    daily_report_sent: bool = False
    error: str | None = None


class CarryNotifier:
    """Out-of-band, read-only SQLite event tailer + scheduled daily email reporter."""

    def __init__(
        self,
        *,
        state_path: Path,
        config: EmailConfig,
        plan: CarryPlan | None = None,
        notifier_state_path: Path | None = None,
        sender: SmtpEmailSender | None = None,
        market_snapshot_provider: Callable[[], Mapping[str, Any]] | None = None,
        venue_margins_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        skip_existing_on_first_run: bool = False,
        max_partial_retries: int = _DEFAULT_MAX_PARTIAL_RETRIES,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state_path = Path(state_path).resolve()
        self.config = config
        self.plan = plan
        self.notifier_state_path = (
            Path(notifier_state_path).resolve()
            if notifier_state_path is not None
            else default_notifier_state_path(self.state_path)
        )
        self.notifier_lock_path = Path(f"{self.notifier_state_path}.lock")
        self.sender = sender if sender is not None else SmtpEmailSender(config)
        self.market_snapshot_provider = market_snapshot_provider
        self.venue_margins_provider = venue_margins_provider
        self.skip_existing_on_first_run = skip_existing_on_first_run
        self.max_partial_retries = max(0, int(max_partial_retries))
        self._log = logger or _LOG

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._final_flush_deadline: float | None = None
        self._consecutive_send_failures = 0
        self._next_retry_ts = 0

    def _get_market_snapshot(self, now_s: int) -> dict[str, Any]:
        if self.market_snapshot_provider is not None:
            try:
                snap = self.market_snapshot_provider()
                if isinstance(snap, Mapping) and snap:
                    return dict(snap)
            except Exception:
                pass
        if self.plan is not None and self.plan.runtime.record_dir is not None:
            return _load_latest_recorded_market_snapshot(
                self.plan.runtime.record_dir,
                now_s=now_s,
                max_age_secs=_max_snapshot_age_secs(self.plan),
            )
        return {}

    def _get_venue_margins(self) -> Sequence[Mapping[str, Any]] | None:
        if self.venue_margins_provider is not None:
            try:
                res = self.venue_margins_provider()
                if res is not None:
                    return list(res)
            except Exception:
                pass
        return None

    def _record_send_failure(self, now_s: int, exc: Exception) -> str:
        self._consecutive_send_failures += 1
        backoff = min(600, 15 * (2 ** min(6, self._consecutive_send_failures - 1)))
        self._next_retry_ts = now_s + backoff
        msg = sanitize_error(exc, secrets=self.sender._collect_secrets())
        self._log.warning("[carry.notifier] email send failed (backoff=%ss): %s", backoff, msg)
        return msg

    def _call_sender_send(
        self,
        subject: str,
        body: str,
        *,
        recipients: Sequence[str] | None = None,
        timeout_secs: float | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(self.sender.send)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if recipients is not None and (has_var_kw or "recipients" in sig.parameters):
                kwargs["recipients"] = recipients
            if timeout_secs is not None and (has_var_kw or "timeout_secs" in sig.parameters):
                kwargs["timeout_secs"] = timeout_secs
        except (TypeError, ValueError):
            pass
        self.sender.send(subject, body, **kwargs)

    def _deliver_for_key(
        self,
        *,
        state: NotifierState,
        delivery_key: str,
        subject: str,
        body: str,
        now_s: int,
        deadline_mono: float | None = None,
    ) -> tuple[bool, str | None]:
        eff_timeout: float | None = None
        if deadline_mono is not None:
            rem = deadline_mono - time.monotonic()
            if rem <= 0.05:
                return False, "shutdown_flush_budget_exhausted"
            eff_timeout = min(self.config.timeout_secs, max(0.1, rem))

        was_pending = delivery_key in state.pending_recipients
        target_recipients: list[str] | None = None
        if was_pending:
            configured_lower = {r.lower(): r for r in self.config.recipients}
            filtered: list[str] = []
            seen_f: set[str] = set()
            for r in state.pending_recipients.get(delivery_key, []):
                low = str(r).strip().lower()
                if low in configured_lower and low not in seen_f:
                    seen_f.add(low)
                    filtered.append(configured_lower[low])
            if not filtered:
                state.pending_recipients.pop(delivery_key, None)
                state.pending_retry_counts.pop(delivery_key, None)
                _save_notifier_state(self.notifier_state_path, state)
                return True, None
            target_recipients = filtered

        def _drop_pending(reason: str, dropped_addrs: Sequence[str], exc: Exception) -> tuple[bool, str | None]:
            msg = sanitize_error(exc, secrets=self.sender._collect_secrets())
            addrs_str = f" ({', '.join(dropped_addrs)})" if dropped_addrs else ""
            self._log.warning("[carry.notifier] dropping %s%s for %s: %s", reason, addrs_str, delivery_key, msg)
            state.pending_recipients.pop(delivery_key, None)
            state.pending_retry_counts.pop(delivery_key, None)
            self._consecutive_send_failures = 0
            self._next_retry_ts = 0
            _save_notifier_state(self.notifier_state_path, state)
            return True, None

        try:
            self._call_sender_send(subject, body, recipients=target_recipients, timeout_secs=eff_timeout)
            state.pending_recipients.pop(delivery_key, None)
            state.pending_retry_counts.pop(delivery_key, None)
            self._consecutive_send_failures = 0
            self._next_retry_ts = 0
            return True, None
        except PartialEmailSendError as exc:
            transient = list(exc.refused_recipients)
            if not transient:
                return _drop_pending("unrecoverable recipients", exc.permanent_recipients, exc)
            retries_used = (state.pending_retry_counts.get(delivery_key, 0) + 1) if was_pending else 0
            if retries_used >= self.max_partial_retries:
                return _drop_pending(f"pending recipients after {retries_used} partial retries", transient, exc)
            state.pending_recipients[delivery_key] = transient
            state.pending_retry_counts[delivery_key] = retries_used
            _save_notifier_state(self.notifier_state_path, state)
            return False, self._record_send_failure(now_s, exc)
        except Exception as exc:
            if was_pending:
                retries_used = state.pending_retry_counts.get(delivery_key, 0) + 1
                if retries_used >= self.max_partial_retries:
                    return _drop_pending(
                        f"pending recipients after {retries_used} retry failures", target_recipients or (), exc
                    )
                state.pending_retry_counts[delivery_key] = retries_used
                _save_notifier_state(self.notifier_state_path, state)
            return False, self._record_send_failure(now_s, exc)

    def send_test_email(self, *, config_label: str = "carry", now_s: int | None = None) -> None:
        ts_now = int(time.time()) if now_s is None else int(now_s)
        subject = "Test Email — SMTP Connectivity Verified"
        body = "\n".join(
            [
                "Route A Carry Out-of-Band Email Notifier Test",
                f"Timestamp UTC: {_fmt_utc(ts_now)}",
                f"Target Config: {config_label}",
                f"State Path: {self.state_path}",
                f"SMTP Endpoint: {self.config.host}:{self.config.port} (secure={self.config.secure})",
                f"Recipients: {', '.join(self.config.recipients)}",
            ]
        )
        self.sender.send(subject, body)

    def send_daily_report_now(
        self, *, now_s: int | None = None, lock_timeout_secs: float | None = 5.0
    ) -> tuple[bool, str | None]:
        ts_now = int(time.time()) if now_s is None else int(now_s)
        if not self.config.enabled:
            return False, "email alerts disabled"
        try:
            with _NotifierStateLock(self.notifier_lock_path, timeout_secs=lock_timeout_secs):
                state = _load_notifier_state(self.notifier_state_path, self._log)
                snap = self._get_market_snapshot(ts_now)
                margins = self._get_venue_margins()
                report = build_daily_report_data(
                    self.state_path, plan=self.plan, now_s=ts_now, market_snapshot=snap, venue_margins=margins
                )
                subject, body = render_daily_report_email(report)
                ok, err = self._deliver_for_key(
                    state=state,
                    delivery_key=f"daily:{_utc_day(ts_now)}",
                    subject=subject,
                    body=body,
                    now_s=ts_now,
                )
                if ok:
                    state.last_daily_report_utc_day = _utc_day(ts_now)
                    _save_notifier_state(self.notifier_state_path, state)
                return ok, err
        except TimeoutError as exc:
            err = sanitize_error(exc, secrets=self.sender._collect_secrets())
            self._log.warning("[carry.notifier] daily report lock timeout: %s", err)
            return False, err
        except Exception as exc:
            err = sanitize_error(exc, secrets=self.sender._collect_secrets())
            self._log.warning("[carry.notifier] daily report failed: %s", err)
            return False, err

    @staticmethod
    def _load_db_context(
        conn: sqlite3.Connection,
    ) -> tuple[set[str], int | None, int, dict[str, str], int]:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        db_created_ts: int | None = None
        if "meta" in tables:
            mrow = conn.execute("SELECT created_ts FROM meta WHERE id=1").fetchone()
            if mrow is not None and mrow["created_ts"] is not None:
                db_created_ts = int(mrow["created_ts"])
        max_seq = 0
        if "events" in tables:
            srow = conn.execute("SELECT MAX(seq) AS m FROM events").fetchone()
            if srow is not None and srow["m"] is not None:
                max_seq = int(srow["m"])
        halts: dict[str, str] = {}
        if "runtime_flags" in tables:
            for r in conn.execute("SELECT key, value FROM runtime_flags WHERE key LIKE 'HALTED_%' ORDER BY key ASC").fetchall():
                halts[str(r["key"])] = str(r["value"])
        open_cnt = 0
        if "positions" in tables:
            prow = conn.execute("SELECT COUNT(*) AS c FROM positions WHERE status != 'CLOSED'").fetchone()
            if prow is not None:
                open_cnt = int(prow["c"])
        return tables, db_created_ts, max_seq, halts, open_cnt

    @staticmethod
    def _fetch_pos_and_orders(
        conn: sqlite3.Connection, tables: set[str], pid: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        pos_row = (
            conn.execute("SELECT * FROM positions WHERE position_id=?", (pid,)).fetchone()
            if "positions" in tables
            else None
        )
        pos = dict(pos_row) if pos_row is not None else None
        orders = (
            [dict(r) for r in conn.execute("SELECT * FROM orders WHERE position_id=? ORDER BY created_ts ASC", (pid,)).fetchall()]
            if "orders" in tables
            else []
        )
        return pos, orders

    @staticmethod
    def _fetch_created_payload(conn: sqlite3.Connection, tables: set[str], pid: str) -> dict[str, Any]:
        if "events" not in tables:
            return {}
        rows = conn.execute("SELECT payload FROM events WHERE kind='position_created' ORDER BY seq DESC LIMIT 100").fetchall()
        for r in rows:
            data = _safe_json_loads(r["payload"])
            if str(data.get("position_id") or "") == pid:
                return data
        return {}

    def _build_alert_for_event(
        self,
        *,
        kind: str,
        payload: Mapping[str, Any],
        evt_ts: int,
        seq: int,
        halts: Mapping[str, str],
        open_cnt: int,
    ) -> tuple[str, str, str] | None:
        if kind.startswith("halt:"):
            key = kind.split(":", 1)[1]
            reason = str(payload.get("reason") or halts.get(key) or "unknown")
            subj, body = render_risk_alert_email(
                severity="CRITICAL",
                alert_type=key,
                title=f"{key}: {reason[:80]}",
                ts_s=evt_ts,
                details=f"System entered {key} ({reason})",
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint="Inspect open positions, exchange balances, and logs before clearing halt.",
            )
            return f"halt:{key}:{reason}", subj, body

        if kind == "emergency_close_manual_takeover":
            pid = str(payload.get("position_id") or "")
            subj, body = render_risk_alert_email(
                severity="CRITICAL",
                alert_type="manual_takeover",
                title=f"Manual Takeover Required ({pid})",
                ts_s=evt_ts,
                details=(
                    f"Emergency close exhausted retries for {pid}: reason={payload.get('reason')} "
                    f"rem_long={payload.get('remaining_long')} rem_short={payload.get('remaining_short')} "
                    f"failures=(L={payload.get('long_failures')}, S={payload.get('short_failures')})"
                ),
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint="Manually flatten residual exposure on exchange and reconcile ledger.",
            )
            return f"manual_takeover:{pid}", subj, body

        if kind in ("dual_taker_fallback_unhedged", "dual_taker_close_fallback_shortfall", "hedge_fallback_unhedged"):
            pid = str(payload.get("position_id") or "")
            subj, body = render_risk_alert_email(
                severity="HIGH",
                alert_type="unhedged",
                title=f"Unhedged Exposure ({kind} | {pid})",
                ts_s=evt_ts,
                details=f"Execution hedge mismatch on {pid}: {json.dumps(payload, sort_keys=True)}",
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint="Verify single-leg residual exposure and unhedged streak.",
            )
            return f"unhedged:{kind}:{pid}", subj, body

        if kind == "position_risk_closing":
            pid = str(payload.get("position_id") or "")
            sym = str(payload.get("symbol") or "")
            reason = str(payload.get("close_reason") or "")
            low = reason.lower()
            if low.startswith("soft_margin_guard"):
                atype, sev = "soft_margin_guard", "HIGH"
                tkey = f"soft_margin_guard:{pid}"
            elif low.startswith("margin_guard"):
                atype, sev = "margin_guard", "CRITICAL"
                tkey = f"margin_guard:{pid}"
            elif low.startswith(("unhedged", "daily_loss_kill", "consecutive_unhedged_kill", "shutdown_", "close_only_hedge_race")):
                atype, sev = "unhedged", "CRITICAL"
                tkey = f"risk_closing:{atype}:{pid}"
            else:
                atype, sev = "risk_closing", "HIGH"
                tkey = f"risk_closing:{reason}:{pid}"
            subj, body = render_risk_alert_email(
                severity=sev,
                alert_type=atype,
                title=f"{atype} triggered for {sym} ({pid})",
                ts_s=evt_ts,
                details=(
                    f"Position {pid} ({sym} {payload.get('long_venue')}->{payload.get('short_venue')}) "
                    f"entered CLOSING due to {reason} (L={payload.get('long_base_qty')}, S={payload.get('short_base_qty')})"
                ),
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
            )
            return tkey, subj, body

        if kind == "slow_poll_failed":
            consec = int(payload.get("consecutive_failures") or 0)
            if consec < self.config.slow_poll_fail_alert_threshold:
                return None
            subj, body = render_risk_alert_email(
                severity="HIGH",
                alert_type="slow_poll_failed",
                title=f"Slow Poll Failing ({consec} consecutive errors)",
                ts_s=evt_ts,
                details=f"Slow snapshot poll failed {consec} times consecutively: {payload.get('error')}",
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint="Check network/proxy connectivity and venue REST endpoints.",
            )
            return "slow_poll_failed", subj, body

        if kind == "venue_metadata_stale":
            venue = str(payload.get("venue") or "UNKNOWN")
            subj, body = render_risk_alert_email(
                severity="HIGH",
                alert_type="stale_metadata",
                title=f"{venue} Metadata Stale — New Entries Paused",
                ts_s=evt_ts,
                details=f"Venue {venue} contract metadata refresh failed and expired: {payload.get('reason')}",
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint=f"Inspect {venue} contracts endpoint health; existing positions remain close-only.",
            )
            return f"venue_metadata_stale:{venue}", subj, body

        if kind == "graceful_shutdown_timeout":
            subj, body = render_risk_alert_email(
                severity="CRITICAL",
                alert_type="graceful_shutdown_timeout",
                title="Graceful Shutdown Drain Timed Out",
                ts_s=evt_ts,
                details=f"Shutdown drain timed out after {payload.get('elapsed_secs')}s; blockers={payload.get('blockers')}",
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
            )
            return "graceful_shutdown_timeout", subj, body

        if kind == "funding_reconcile_deviation":
            pid = str(payload.get("position_id") or "")
            sym = str(payload.get("symbol") or "")
            venue = str(payload.get("venue") or "")
            settle_ts = payload.get("settle_ts")
            inferred = payload.get("inferred_funding_usd")
            actual = payload.get("actual_funding_usd")
            diff = payload.get("diff_usd")
            rel_pct = payload.get("rel_diff_pct")
            bill_id = payload.get("bill_id")
            subj, body = render_risk_alert_email(
                severity="HIGH",
                alert_type="funding_reconcile_deviation",
                title=f"Funding Bill Deviation ({venue} {sym} | {pid})",
                ts_s=evt_ts,
                details=(
                    f"Position {pid} ({sym} on {venue}, settle_ts={settle_ts}) funding mismatch: "
                    f"inferred={inferred} USD vs actual={actual} USD "
                    f"(diff={diff} USD, rel={rel_pct}%, bill_id={bill_id})"
                ),
                halts=halts,
                open_positions_count=open_cnt,
                seq=seq,
                action_hint="Inspect exchange funding bill history vs public funding rate snapshot.",
            )
            return f"funding_reconcile_deviation:{pid}:{venue}:{settle_ts}", subj, body

        return None

    def _check_runtime_guards(
        self,
        *,
        conn: sqlite3.Connection,
        tables: set[str],
        state: NotifierState,
        halts: Mapping[str, str],
        open_cnt: int,
        now_s: int,
        snap: Mapping[str, Any],
        handled_halt_keys: set[str] | None = None,
        deadline_mono: float | None = None,
    ) -> tuple[int, int, str | None]:
        sent = 0
        throttled = 0
        skip_halts = handled_halt_keys or set()

        def _throttled(key: str) -> bool:
            prev = state.alert_last_sent.get(key)
            if prev is None:
                return False
            if self.config.alert_cooldown_secs <= 0:
                return False
            return (now_s - prev) < self.config.alert_cooldown_secs

        for hkey, hreason in sorted(halts.items()):
            tkey = f"halt:{hkey}:{hreason}"
            if tkey in skip_halts:
                continue
            if self.config.alert_cooldown_secs <= 0 and tkey in state.alert_last_sent:
                continue
            if _throttled(tkey):
                continue
            subj, body = render_risk_alert_email(
                severity="CRITICAL",
                alert_type=hkey,
                title=f"{hkey}: {hreason[:80]}",
                ts_s=now_s,
                details=f"Active runtime_flags halt detected: {hkey}={hreason}",
                halts=halts,
                open_positions_count=open_cnt,
                action_hint="Inspect runtime_flags and reconcile before clearing halt.",
            )
            ok, err = self._deliver_for_key(
                state=state,
                delivery_key=f"guard:{tkey}",
                subject=subj,
                body=body,
                now_s=now_s,
                deadline_mono=deadline_mono,
            )
            if not ok:
                return sent, throttled, err
            state.alert_last_sent[tkey] = now_s
            _save_notifier_state(self.notifier_state_path, state)
            sent += 1

        if "positions" in tables and snap:
            risk = self.plan.risk if self.plan is not None else CarryRiskPolicy()
            guard_pct = float(risk.soft_margin_guard_pct if risk.soft_margin_guard_pct > 0 else risk.margin_guard_pct)
            guard_label = "soft_margin_guard" if risk.soft_margin_guard_pct > 0 else "margin_guard"
            max_age = _max_snapshot_age_secs(self.plan)
            snap_meta_ts = _extract_snap_meta_ts(snap)
            rows = conn.execute("SELECT * FROM positions WHERE status='OPEN' ORDER BY position_id ASC").fetchall()
            for r in rows:
                pid = str(r["position_id"])
                sym = str(r["symbol"])
                lv = str(r["long_venue"])
                sv = str(r["short_venue"])
                stored_l = _safe_float(r["entry_l"])
                stored_s = _safe_float(r["entry_s"])
                entry_l = stored_l if (stored_l is not None and stored_l > 0) else 0.0
                entry_s = stored_s if (stored_s is not None and stored_s > 0) else 0.0
                if entry_l <= 0 or entry_s <= 0:
                    _, orders = self._fetch_pos_and_orders(conn, tables, pid)
                    vwaps = _calc_leg_vwaps(
                        orders,
                        iid_long=str(r["iid_long"]),
                        iid_short=str(r["iid_short"]),
                    )
                    if entry_l <= 0 and vwaps["open_long_vwap"] is not None:
                        entry_l = vwaps["open_long_vwap"]
                    if entry_s <= 0 and vwaps["open_short_vwap"] is not None:
                        entry_s = vwaps["open_short_vwap"]
                sym_snap = snap.get(sym, {})
                leg_l_snap = _fresh_leg_snap(
                    sym_snap.get(lv) if isinstance(sym_snap, Mapping) else None,
                    now_s=now_s,
                    max_age_secs=max_age,
                    fallback_ts=snap_meta_ts,
                )
                leg_s_snap = _fresh_leg_snap(
                    sym_snap.get(sv) if isinstance(sym_snap, Mapping) else None,
                    now_s=now_s,
                    max_age_secs=max_age,
                    fallback_ts=snap_meta_ts,
                )
                mid_l = _extract_leg_mid(leg_l_snap)
                mid_s = _extract_leg_mid(leg_s_snap)
                adv_l = ((entry_l - mid_l) / entry_l * 100.0) if (mid_l is not None and entry_l > 0) else 0.0
                adv_s = ((mid_s - entry_s) / entry_s * 100.0) if (mid_s is not None and entry_s > 0) else 0.0
                worst = max(0.0, adv_l, adv_s)
                if guard_pct > 0 and worst >= 0.80 * guard_pct:
                    tkey = f"margin_guard:approaching:{pid}"
                    if _throttled(tkey):
                        throttled += 1
                        continue
                    subj, body = render_risk_alert_email(
                        severity="HIGH",
                        alert_type=f"{guard_label}_approaching",
                        title=f"{sym} ({pid}) Approaching {guard_label} ({worst:.2f}% / {guard_pct:.2f}%)",
                        ts_s=now_s,
                        details=(
                            f"Position {pid} ({sym} {lv}->{sv}) single-leg adverse move={worst:.2f}% "
                            f"(L_adv={adv_l:.2f}%, S_adv={adv_s:.2f}%) vs threshold={guard_pct:.2f}%"
                        ),
                        halts=halts,
                        open_positions_count=open_cnt,
                    )
                    ok, err = self._deliver_for_key(
                        state=state,
                        delivery_key=f"guard:{tkey}",
                        subject=subj,
                        body=body,
                        now_s=now_s,
                        deadline_mono=deadline_mono,
                    )
                    if not ok:
                        return sent, throttled, err
                    state.alert_last_sent[tkey] = now_s
                    _save_notifier_state(self.notifier_state_path, state)
                    sent += 1

        raw_margins = self._get_venue_margins()
        if raw_margins is None:
            raw_margins = _read_equity_snapshots(conn)
        if raw_margins:
            eq_poll_s = int(self.plan.runtime.equity_poll_secs) if self.plan is not None else 300
            max_eq_age_s = max(3600, 6 * eq_poll_s)
            risk_pol = self.plan.risk if self.plan is not None else CarryRiskPolicy()
            leg_notional = float(risk_pol.leg_notional_usd)

            fresh_margins: list[tuple[str, float, float, float | None]] = []
            for vm in raw_margins:
                venue = str(vm.get("venue") or "").upper()
                if not venue:
                    continue
                raw_ts = vm.get("ts_s", vm.get("ts"))
                if raw_ts is not None and not isinstance(raw_ts, bool):
                    try:
                        ts_val = int(raw_ts)
                        if ts_val > 0 and (now_s - ts_val) > max_eq_age_s:
                            continue
                    except (TypeError, ValueError):
                        pass
                eq = _safe_float(vm.get("equity_usd"))
                avail = _safe_float(vm.get("available_margin_usd"))
                mratio = _safe_float(vm.get("margin_ratio"))
                if eq is None or avail is None:
                    continue
                fresh_margins.append((venue, avail, eq, mratio))

            tight: list[tuple[str, float, float, float | None]] = []
            idle: list[tuple[str, float, float]] = []
            for venue, avail, eq, mratio in fresh_margins:
                if eq <= 0 or avail <= 0:
                    tight.append((venue, avail, eq, mratio))
                    continue
                avail_ratio = avail / eq
                if avail_ratio < 0.25 or avail < leg_notional or (mratio is not None and mratio >= 0.70):
                    tight.append((venue, avail, eq, mratio))
                elif avail_ratio >= 0.50 and avail >= max(2.0 * leg_notional, 100.0):
                    idle.append((venue, avail, eq))

            for t_venue, t_avail, t_eq, t_mr in tight:
                mr_str = f", margin_ratio={t_mr:.1%}" if t_mr is not None else ""
                best_idle = max(idle, key=lambda item: item[1], default=None) if len(fresh_margins) >= 2 else None
                transfer = 0.0
                if t_eq <= 0:
                    sev = "CRITICAL"
                    if best_idle is not None:
                        target_avail = 1.5 * leg_notional
                        need = max(0.0, target_avail - max(0.0, t_avail))
                        transfer = min(need, max(0.0, best_idle[1] - max(leg_notional, 50.0)))
                    tkey = f"margin_watermark:{t_venue}"
                    alert_type = "margin_watermark"
                    title = f"{t_venue} Equity Depleted (equity=${t_eq:.2f}, avail=${t_avail:.2f})"
                    if best_idle is not None and transfer >= 10.0:
                        details = (
                            f"{t_venue} equity depleted (equity=${t_eq:.2f}, avail=${t_avail:.2f}{mr_str}) while "
                            f"{best_idle[0]} holds idle collateral (avail=${best_idle[1]:.2f}); "
                            f"consider transferring ~${transfer:.0f} USDT from {best_idle[0]} to {t_venue}."
                        )
                        action_hint = (
                            f"Inspect {t_venue} immediately or rebalance ~${transfer:.0f} USDT from {best_idle[0]}."
                        )
                    else:
                        details = f"{t_venue} equity depleted: avail=${t_avail:.2f}, equity=${t_eq:.2f}{mr_str}."
                        action_hint = f"Inspect {t_venue} collateral and open exposure immediately."
                else:
                    avail_ratio = t_avail / t_eq
                    sev = (
                        "CRITICAL"
                        if (t_avail <= 0 or avail_ratio < 0.10 or (t_mr is not None and t_mr >= 0.85))
                        else "HIGH"
                    )
                    if best_idle is not None:
                        target_avail = max(0.35 * t_eq, 1.5 * leg_notional)
                        need = max(0.0, target_avail - t_avail)
                        transfer = min(need, max(0.0, best_idle[1] - max(leg_notional, 50.0)))

                    if best_idle is not None and transfer >= 10.0:
                        tkey = f"margin_imbalance:{t_venue}"
                        alert_type = "margin_imbalance"
                        title = f"Cross-Venue Margin Imbalance ({t_venue} tight vs {best_idle[0]} idle)"
                        details = (
                            f"{t_venue} available margin low (${t_avail:.2f}/${t_eq:.2f}{mr_str}) while "
                            f"{best_idle[0]} holds idle collateral (avail=${best_idle[1]:.2f}); "
                            f"consider transferring ~${transfer:.0f} USDT from {best_idle[0]} to {t_venue}."
                        )
                        action_hint = f"Rebalance ~${transfer:.0f} USDT from {best_idle[0]} to {t_venue}."
                    else:
                        tkey = f"margin_watermark:{t_venue}"
                        alert_type = "margin_watermark"
                        title = f"{t_venue} Low Available Margin (${t_avail:.2f}/${t_eq:.2f})"
                        details = (
                            f"{t_venue} margin watermark breached: avail=${t_avail:.2f}, "
                            f"equity=${t_eq:.2f} ({avail_ratio:.1%} free{mr_str})."
                        )
                        action_hint = f"Inspect {t_venue} collateral and open exposure."

                if _throttled(tkey):
                    throttled += 1
                    continue
                subj, body = render_risk_alert_email(
                    severity=sev,
                    alert_type=alert_type,
                    title=title,
                    ts_s=now_s,
                    details=details,
                    halts=halts,
                    open_positions_count=open_cnt,
                    action_hint=action_hint,
                )
                ok, err = self._deliver_for_key(
                    state=state,
                    delivery_key=f"guard:{tkey}",
                    subject=subj,
                    body=body,
                    now_s=now_s,
                    deadline_mono=deadline_mono,
                )
                if not ok:
                    return sent, throttled, err
                state.alert_last_sent[tkey] = now_s
                _save_notifier_state(self.notifier_state_path, state)
                sent += 1

        return sent, throttled, None

    def poll_once(
        self,
        *,
        now_s: int | None = None,
        respect_backoff: bool = False,
        timeout_budget_secs: float | None = None,
    ) -> PollSummary:
        """Poll SQLite read-only once, dispatch new events/alerts/daily report, never raising."""
        if not self.config.enabled:
            return PollSummary()
        ts_now = int(time.time()) if now_s is None else int(now_s)
        if respect_backoff and ts_now < self._next_retry_ts:
            return PollSummary()

        deadline_mono = (
            (time.monotonic() + max(0.0, float(timeout_budget_secs)))
            if timeout_budget_secs is not None
            else None
        )
        lock_timeout = 5.0 if deadline_mono is None else max(0.05, deadline_mono - time.monotonic())
        try:
            with _NotifierStateLock(self.notifier_lock_path, timeout_secs=lock_timeout):
                try:
                    conn = _open_readonly_sqlite(self.state_path)
                except FileNotFoundError:
                    return PollSummary()
                except Exception as exc:
                    err = sanitize_error(exc, secrets=self.sender._collect_secrets())
                    self._log.warning("[carry.notifier] sqlite read error: %s", err)
                    return PollSummary(error=err)

                processed = 0
                emails_sent = 0
                throttled = 0
                daily_sent = False
                send_err: str | None = None
                try:
                    state = _load_notifier_state(self.notifier_state_path, self._log)
                    tables, db_created_ts, max_seq, halts, open_cnt = self._load_db_context(conn)

                    if state.db_created_ts is not None and db_created_ts is not None and state.db_created_ts != db_created_ts:
                        state.last_seq = 0
                        state.pending_recipients.clear()
                        state.pending_retry_counts.clear()
                    elif max_seq < state.last_seq:
                        state.last_seq = 0
                        state.pending_recipients.clear()
                        state.pending_retry_counts.clear()
                    if db_created_ts is not None:
                        state.db_created_ts = db_created_ts

                    if state.first_seen_ts is None:
                        state.first_seen_ts = ts_now
                        if self.skip_existing_on_first_run:
                            state.last_seq = max_seq
                        sched_today = _scheduled_daily_ts(
                            ts_now, self.config.daily_report_hour_utc, self.config.daily_report_minute_utc
                        )
                        if ts_now >= sched_today + 3600 and state.last_daily_report_utc_day is None:
                            state.last_daily_report_utc_day = _utc_day(ts_now)
                        _save_notifier_state(self.notifier_state_path, state)

                    snap: dict[str, Any] | None = None

                    def _snap() -> dict[str, Any]:
                        nonlocal snap
                        if snap is None:
                            snap = self._get_market_snapshot(ts_now)
                        return snap

                    handled_halt_keys: set[str] = set()
                    if "events" in tables:
                        ev_rows = conn.execute(
                            "SELECT seq, ts, kind, payload FROM events WHERE seq > ? ORDER BY seq ASC LIMIT 500",
                            (state.last_seq,),
                        ).fetchall()
                        for ev in ev_rows:
                            if deadline_mono is not None and (deadline_mono - time.monotonic()) <= 0.05:
                                send_err = "shutdown_flush_budget_exhausted"
                                break
                            seq = int(ev["seq"])
                            evt_ts = int(ev["ts"])
                            kind = str(ev["kind"])
                            payload = _safe_json_loads(ev["payload"])
                            dkey = f"seq:{seq}"

                            if kind in _NON_NOTIFIABLE_EVENTS or kind.startswith("clear_halt:"):
                                state.last_seq = seq
                                processed += 1
                                continue

                            if kind == "position_opened":
                                pid = str(payload.get("position_id") or "")
                                if pid and pid not in state.notified_open_pids:
                                    pos, orders = self._fetch_pos_and_orders(conn, tables, pid)
                                    if pos is not None:
                                        created = self._fetch_created_payload(conn, tables, pid)
                                        subj, body = render_open_email(
                                            pos=pos,
                                            orders=orders,
                                            created_payload=created,
                                            plan=self.plan,
                                            market_snapshot=_snap(),
                                            now_s=ts_now,
                                        )
                                        ok, err = self._deliver_for_key(
                                            state=state,
                                            delivery_key=dkey,
                                            subject=subj,
                                            body=body,
                                            now_s=ts_now,
                                            deadline_mono=deadline_mono,
                                        )
                                        if not ok:
                                            send_err = err
                                            break
                                        emails_sent += 1
                                        state.mark_open_notified(pid)
                                state.last_seq = seq
                                processed += 1
                                _save_notifier_state(self.notifier_state_path, state)
                                continue

                            if kind == "position_closed":
                                pid = str(payload.get("position_id") or "")
                                prev_status = str(payload.get("prev_status") or "") or None
                                if pid and pid not in state.notified_closed_pids:
                                    pos, orders = self._fetch_pos_and_orders(conn, tables, pid)
                                    if pos is not None and not _is_zero_fill_aborted_entry(
                                        pos, orders, prev_status=prev_status
                                    ):
                                        day_str = _utc_day(int(pos.get("closed_ts") or evt_ts))
                                        daily_pnl: Decimal | None = None
                                        if "daily_stats" in tables:
                                            drow = conn.execute(
                                                "SELECT realized_pnl_usd FROM daily_stats WHERE utc_day=?", (day_str,)
                                            ).fetchone()
                                            if drow is not None:
                                                daily_pnl = _safe_dec(drow["realized_pnl_usd"])
                                        subj, body = render_closed_email(
                                            pos=pos, orders=orders, daily_pnl_usd=daily_pnl
                                        )
                                        ok, err = self._deliver_for_key(
                                            state=state,
                                            delivery_key=dkey,
                                            subject=subj,
                                            body=body,
                                            now_s=ts_now,
                                            deadline_mono=deadline_mono,
                                        )
                                        if not ok:
                                            send_err = err
                                            break
                                        emails_sent += 1
                                        state.mark_closed_notified(pid)
                                state.last_seq = seq
                                processed += 1
                                _save_notifier_state(self.notifier_state_path, state)
                                continue

                            alert = self._build_alert_for_event(
                                kind=kind,
                                payload=payload,
                                evt_ts=evt_ts,
                                seq=seq,
                                halts=halts,
                                open_cnt=open_cnt,
                            )
                            if alert is not None:
                                tkey, subj, body = alert
                                if tkey.startswith("halt:"):
                                    handled_halt_keys.add(tkey)
                                prev_sent = state.alert_last_sent.get(tkey)
                                if (
                                    dkey not in state.pending_recipients
                                    and prev_sent is not None
                                    and self.config.alert_cooldown_secs > 0
                                    and (ts_now - prev_sent) < self.config.alert_cooldown_secs
                                ):
                                    throttled += 1
                                    state.last_seq = seq
                                    processed += 1
                                    _save_notifier_state(self.notifier_state_path, state)
                                    continue
                                ok, err = self._deliver_for_key(
                                    state=state,
                                    delivery_key=dkey,
                                    subject=subj,
                                    body=body,
                                    now_s=ts_now,
                                    deadline_mono=deadline_mono,
                                )
                                if not ok:
                                    send_err = err
                                    break
                                emails_sent += 1
                                state.alert_last_sent[tkey] = ts_now
                                state.last_seq = seq
                                processed += 1
                                _save_notifier_state(self.notifier_state_path, state)
                                continue

                            state.last_seq = seq
                            processed += 1

                        if processed > 0 and send_err is None:
                            _save_notifier_state(self.notifier_state_path, state)

                    if send_err is None:
                        g_sent, g_throt, g_err = self._check_runtime_guards(
                            conn=conn,
                            tables=tables,
                            state=state,
                            halts=halts,
                            open_cnt=open_cnt,
                            now_s=ts_now,
                            snap=_snap(),
                            handled_halt_keys=handled_halt_keys,
                            deadline_mono=deadline_mono,
                        )
                        emails_sent += g_sent
                        throttled += g_throt
                        send_err = g_err

                    if send_err is None and self.config.daily_report_enabled:
                        today_str = _utc_day(ts_now)
                        sched_ts = _scheduled_daily_ts(
                            ts_now, self.config.daily_report_hour_utc, self.config.daily_report_minute_utc
                        )
                        if state.last_daily_report_utc_day != today_str and ts_now >= sched_ts:
                            margins = self._get_venue_margins()
                            report = build_daily_report_data(
                                self.state_path,
                                plan=self.plan,
                                now_s=ts_now,
                                market_snapshot=_snap(),
                                venue_margins=margins,
                            )
                            subj, body = render_daily_report_email(report)
                            ok, err = self._deliver_for_key(
                                state=state,
                                delivery_key=f"daily:{today_str}",
                                subject=subj,
                                body=body,
                                now_s=ts_now,
                                deadline_mono=deadline_mono,
                            )
                            if not ok:
                                send_err = err
                            else:
                                emails_sent += 1
                                daily_sent = True
                                state.last_daily_report_utc_day = today_str
                                _save_notifier_state(self.notifier_state_path, state)

                    return PollSummary(
                        processed_events=processed,
                        emails_sent=emails_sent,
                        throttled=throttled,
                        daily_report_sent=daily_sent,
                        error=send_err,
                    )
                except Exception as exc:
                    err = sanitize_error(exc, secrets=self.sender._collect_secrets())
                    self._log.warning("[carry.notifier] poll failure isolated: %s", err)
                    return PollSummary(
                        processed_events=processed,
                        emails_sent=emails_sent,
                        throttled=throttled,
                        daily_report_sent=daily_sent,
                        error=err,
                    )
                finally:
                    conn.close()
        except TimeoutError as exc:
            err = sanitize_error(exc, secrets=self.sender._collect_secrets())
            self._log.warning("[carry.notifier] lock timeout isolated: %s", err)
            return PollSummary(error=err)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.poll_once(respect_backoff=True)
            self._stop_event.wait(self.config.poll_secs)
        deadline = self._final_flush_deadline
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining > 0.05:
                self.poll_once(respect_backoff=False, timeout_budget_secs=remaining)

    def start(self) -> bool:
        """Start background daemon watcher thread if email alerts are enabled."""
        if not self.config.enabled:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._final_flush_deadline = None
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="carry-email-notifier", daemon=True
        )
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """Signal watcher thread to exit, run one bounded final flush off-thread, and join."""
        budget = max(0.0, float(timeout))
        thread = self._thread
        self._final_flush_deadline = (time.monotonic() + budget) if budget > 0 else None
        self._stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=budget)
        self._thread = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Out-of-band read-only Email Notifier sidecar for Route A Carry"
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to carry-*.toml config")
    parser.add_argument("--state", type=Path, default=None, help="Path to carry SQLite state DB")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env file path")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument("--send-test-email", action="store_true", help="Send a test email and exit")
    parser.add_argument("--send-daily-report", action="store_true", help="Send daily report immediately and exit")
    parser.add_argument("--poll-secs", type=float, default=None, help="Override poll interval seconds")
    parser.add_argument("--skip-existing", action="store_true", help="Skip backlog events on first run")
    args = parser.parse_args(argv)

    plan: CarryPlan | None = None
    if args.config is not None:
        try:
            plan = load_carry_plan(args.config)
        except CarryConfigError as exc:
            print(f"[carry.notifier] ConfigError: {exc}", file=sys.stderr)
            return 2

    state_path = args.state if args.state is not None else (plan.state_path if plan is not None else None)
    if state_path is None and not args.send_test_email:
        parser.error("one of --config or --state is required")
    if state_path is None:
        state_path = Path("carry-test.sqlite3")

    cfg = load_email_config(load_env=True, env_file=args.env_file)
    if args.poll_secs is not None and args.poll_secs >= 1.0:
        from dataclasses import replace

        cfg = replace(cfg, poll_secs=min(300.0, float(args.poll_secs)))

    if not cfg.enabled:
        msg = "[carry.notifier] Email alerts disabled or SMTP host/recipients not configured."
        if args.send_test_email or args.send_daily_report:
            print(msg, file=sys.stderr)
            return 2
        print(msg, flush=True)
        return 0

    notifier = CarryNotifier(
        state_path=state_path,
        config=cfg,
        plan=plan,
        skip_existing_on_first_run=args.skip_existing,
    )

    if args.send_test_email:
        try:
            notifier.send_test_email(config_label=str(args.config or state_path))
            print(f"[carry.notifier] Test email sent to {', '.join(cfg.recipients)}", flush=True)
            return 0
        except EmailSendError as exc:
            print(f"[carry.notifier] Test email failed: {exc}", file=sys.stderr)
            return 1

    if args.send_daily_report:
        ok, err = notifier.send_daily_report_now()
        if ok:
            print(f"[carry.notifier] Daily report sent to {', '.join(cfg.recipients)}", flush=True)
            return 0
        print(f"[carry.notifier] Daily report failed: {err}", file=sys.stderr)
        return 1

    if args.once:
        res = notifier.poll_once()
        print(json.dumps(res.__dict__, sort_keys=True), flush=True)
        return 0 if res.error is None else 1

    stop_evt = threading.Event()

    def _on_sig(_signum: int, _frame: Any) -> None:
        stop_evt.set()

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_sig)
            except (ValueError, OSError, RuntimeError):
                pass

    print(
        f"[carry.notifier] Watching {state_path} every {cfg.poll_secs:.1f}s -> {', '.join(cfg.recipients)}",
        flush=True,
    )
    while not stop_evt.is_set():
        notifier.poll_once(respect_backoff=True)
        stop_evt.wait(cfg.poll_secs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
