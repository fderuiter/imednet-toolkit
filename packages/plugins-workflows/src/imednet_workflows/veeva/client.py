"""Minimal Veeva Vault REST client covering what the Clinical Operations connector needs."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

from imednet.errors import ConfigurationError, ImednetError
from imednet.spi.cli import cli_secret_context

DEFAULT_API_VERSION = "v26.3"
MAX_BATCH_SIZE = 500
CLIENT_ID = "imednet-toolkit-veeva-connector"

ACCESS_TOKEN_ENV = "IMEDNET_VEEVA_ACCESS_TOKEN"  # noqa: S105  # pragma: allowlist secret
USERNAME_ENV = "IMEDNET_VEEVA_USERNAME"
PASSWORD_ENV = "IMEDNET_VEEVA_PASSWORD"  # noqa: S105  # pragma: allowlist secret
_TIMEOUT_SECONDS = 60.0

_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
_MAX_ATTEMPTS = 4
_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_THROTTLE_ERRORS = frozenset({"API_LIMIT_EXCEEDED", "RACE_CONDITION"})


class VeevaError(ImednetError):
    """Raised when Vault cannot be reached or answers unexpectedly."""


class VeevaApiError(VeevaError):
    """Raised when Vault rejects a request, carrying Vault's documented error type."""

    def __init__(self, error_type: str, message: str) -> None:
        """Initialize from Vault's ``errors[]`` type and message."""
        super().__init__(f"Vault rejected the request ({error_type}): {message}")
        self.error_type = error_type
        self.vault_message = message


class _TransientError(VeevaError):
    """A failure worth retrying: no connection, or a gateway error."""


@dataclass(frozen=True, slots=True)
class VeevaCredentials:
    """Vault credentials: an API access token, or a user name and password."""

    username: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)

    @property
    def auth_mode(self) -> str:
        """Return ``'access-token'`` or ``'password'`` based on populated fields."""
        return "access-token" if self.access_token else "password"

    def secret_values(self) -> tuple[str, ...]:
        """Return non-empty secret strings held by these credentials for redaction."""
        values: list[str] = []
        if self.password:
            values.append(self.password)
        if self.access_token:
            values.append(self.access_token)
            values.append(f"Bearer {self.access_token}")
        return tuple(values)

    @classmethod
    def from_env(cls) -> VeevaCredentials | None:
        """Read credentials from the environment, or return None when incomplete."""
        token = os.environ.get(ACCESS_TOKEN_ENV, "").strip()
        if token:
            return cls(access_token=token)
        username = os.environ.get(USERNAME_ENV, "").strip()
        password = os.environ.get(PASSWORD_ENV, "")
        return cls(username=username, password=password) if username and password else None


@dataclass(frozen=True, slots=True)
class VaultField:
    """The parts of Vault field metadata that decide whether a value can be written."""

    name: str
    label: str
    type: str
    required: bool
    unique: bool
    editable: bool
    max_length: int | None = None
    picklist: str | None = None
    custom: bool = False
    help_text: str | None = None


@dataclass(frozen=True, slots=True)
class ObjectSummary:
    """One entry in the Vault's list of objects."""

    name: str
    label: str
    active: bool
    custom: bool


@dataclass(frozen=True, slots=True)
class ObjectType:
    """An object type, which decides the fields a record has and which are required."""

    name: str
    label: str
    active: bool
    default: bool
    fields: dict[str, bool]


@dataclass(frozen=True, slots=True)
class VaultObject:
    """Vault object metadata: its fields, and which fields reference other objects."""

    name: str
    fields: dict[str, VaultField]
    references: dict[str, tuple[str, ...]]
    label: str = ""

    def reference_field(self, target: str) -> str | None:
        """Return the field that points at *target*, or None when missing or ambiguous."""
        names = self.references.get(target, ())
        if target in names:
            return target
        # subject__clin is referenced by the standard field subject__v.
        standard = f"{target.rsplit('__', 1)[0]}__v"
        if standard in names:
            return standard
        return names[0] if len(names) == 1 else None


@dataclass(frozen=True, slots=True)
class RowResult:
    """Outcome of one row in a bulk write."""

    ok: bool
    record_id: str | None = None
    error: str | None = None


def validate_host(value: str) -> str:
    """Return a normalized Vault DNS name, rejecting anything other than a bare host."""
    host = value.strip().lower().removeprefix("https://").rstrip("/")
    if not _HOST_RE.match(host):
        raise ConfigurationError(
            f"Invalid Vault DNS {value!r}. Use the host name only, "
            "for example 'mycompany-ctms.veevavault.com'."
        )
    return host


def vql_name(value: str) -> str:
    """Return *value* if it is a safe Vault object or field name for VQL."""
    if not _NAME_RE.match(value):
        raise ConfigurationError(f"Invalid Vault object or field name: {value!r}")
    return value


def vql_id(value: str) -> str:
    """Return *value* if it is a safe Vault record ID for VQL."""
    if not _ID_RE.match(value):
        raise ConfigurationError(f"Invalid Vault record ID: {value!r}")
    return value


def _error_from(payload: Mapping[str, Any]) -> VeevaApiError:
    errors = payload.get("errors")
    first = errors[0] if isinstance(errors, list) and errors else {}
    return VeevaApiError(
        str(first.get("type") or payload.get("errorType") or "UNKNOWN"),
        str(first.get("message") or payload.get("responseMessage") or "No details given."),
    )


def _is_active(raw: Mapping[str, Any]) -> bool:
    """Return False only when Vault says that a component is inactive."""
    status = raw.get("status")
    return not status or "active__v" in status


def _is_custom(raw: Mapping[str, Any]) -> bool:
    return raw.get("source") == "custom" or str(raw["name"]).endswith("__c")


def _parse_field(raw: Mapping[str, Any]) -> VaultField:
    max_length = raw.get("max_length")
    picklist = raw.get("picklist")
    return VaultField(
        name=str(raw["name"]),
        label=str(raw.get("label") or raw["name"]),
        type=str(raw.get("type") or ""),
        required=bool(raw.get("required")),
        unique=bool(raw.get("unique")),
        editable=bool(raw.get("editable"))
        and not raw.get("system_managed_name")
        and _is_active(raw),
        max_length=max_length if isinstance(max_length, int) else None,
        picklist=str(picklist) if picklist else None,
        custom=_is_custom(raw),
        help_text=str(raw.get("help_content") or raw.get("description") or "") or None,
    )


def _parse_type(raw: Mapping[str, Any]) -> ObjectType:
    return ObjectType(
        name=str(raw["name"]),
        label=str(raw.get("label") or raw["name"]),
        active=bool(raw.get("active", True)),
        default=bool(raw.get("default_type")),
        fields={
            str(f["name"]): bool(f.get("required"))
            for f in raw.get("type_fields") or []
            if f.get("name")
        },
    )


class VeevaClient:
    """Synchronous Vault client that logs in lazily and verifies the target Vault."""

    def __init__(
        self,
        host: str,
        vault_id: int,
        credentials: VeevaCredentials,
        *,
        api_version: str = DEFAULT_API_VERSION,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Initialize the client. No request is sent until the first call."""
        if not re.match(r"^v\d{2}\.\d$", api_version):
            raise ConfigurationError(f"Invalid Vault API version: {api_version!r}")
        self.host = validate_host(host)
        self.vault_id = vault_id
        self._credentials = credentials
        self._prefix = f"/api/{api_version}"
        self._session: str | None = None
        self._known_secrets: set[str] = set(credentials.secret_values())
        self._http = httpx.Client(
            base_url=f"https://{self.host}",
            timeout=_TIMEOUT_SECONDS,
            transport=transport,
            headers={"Accept": "application/json", "X-VaultAPI-ClientID": CLIENT_ID},
        )

    def __enter__(self) -> Self:
        """Return this client."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the client."""
        self.close()

    def close(self) -> None:
        """End a session this client opened, then close the connection."""
        try:
            if self._session is not None and self._credentials.access_token is None:
                self._http.delete(
                    f"{self._prefix}/session", headers={"Authorization": self._session}
                )
        except httpx.HTTPError:
            pass  # The session expires by itself; closing must not hide an earlier error.
        finally:
            self._session = None
            self._http.close()

    def _record_secret(self, value: str | None) -> None:
        if value:
            self._known_secrets.add(value)
            if value.startswith("Bearer "):
                raw = value.removeprefix("Bearer ").strip()
                if raw:
                    self._known_secrets.add(raw)

    def active_secrets(self) -> tuple[str, ...]:
        """Return all credential and runtime session secrets observed by this client."""
        secrets_out = set(self._known_secrets)
        if self._session:
            secrets_out.add(self._session)
        return tuple(sorted(secrets_out))

    def _verify_vault_identity(self, payload: Mapping[str, Any]) -> None:
        """Confirm that Vault's auth payload matches the configured ``vault_id`` and ``host``."""
        hosts = {
            str(entry.get("id")): urlsplit(str(entry.get("url") or "")).hostname
            for entry in payload.get("vaultIds") or []
        }
        landed = str(payload.get("vaultId"))
        if landed != str(self.vault_id) or hosts.get(landed) != self.host:
            raise ConfigurationError(
                f"Login landed in Vault {landed} ({hosts.get(landed)}), not the configured "
                f"Vault {self.vault_id} ({self.host}). Nothing was read or written. "
                "Check the Vault DNS, the Vault ID and this user's access."
            )

    def login(self) -> None:
        """Authenticate and confirm the session belongs to the configured Vault."""
        creds = self._credentials
        with cli_secret_context(*self.active_secrets()):
            if creds.access_token:
                bearer = f"Bearer {creds.access_token}"
                self._record_secret(bearer)
                payload = self._send(
                    "GET",
                    f"{self._prefix}/auth",
                    authenticated=False,
                    headers={"Authorization": bearer},
                )
                self._verify_vault_identity(payload)
                self._session = bearer
                return
            payload = self._send(
                "POST",
                f"{self._prefix}/auth",
                authenticated=False,
                data={
                    "username": creds.username or "",
                    "password": creds.password or "",
                    "vaultDNS": self.host,
                },
            )
            # Set before verifying so close() also ends a session opened in the wrong Vault.
            self._session = str(payload.get("sessionId") or "")
            if not self._session:
                raise VeevaError("Vault accepted the login but returned no session.")
            self._record_secret(self._session)
            self._verify_vault_identity(payload)

    def _send(
        self, method: str, url: str, *, authenticated: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        """Send one request, retrying transient failures. Every call here is repeatable."""
        can_relogin = authenticated and self._credentials.access_token is None
        extra_headers = dict(kwargs.pop("headers", None) or {})
        attempt = 0
        while True:
            attempt += 1
            headers: dict[str, str] = dict(extra_headers)
            if authenticated:
                if self._session is None:
                    self.login()
                headers["Authorization"] = self._session or ""
            try:
                with cli_secret_context(*self.active_secrets()):
                    return self._send_once(method, url, headers=headers, **kwargs)
            except VeevaApiError as exc:
                if exc.error_type == "INVALID_SESSION_ID" and can_relogin:
                    can_relogin = False
                    self._session = None
                    continue
                delay = 10.0 * attempt if exc.error_type in _THROTTLE_ERRORS else None
                failure: VeevaError = exc
            except _TransientError as exc:
                delay = 2.0**attempt
                failure = exc
            if delay is None or not authenticated or attempt >= _MAX_ATTEMPTS:
                raise failure
            time.sleep(delay)

    def _send_once(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        """Send one request and return its payload, or raise what Vault reported."""
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise _TransientError(
                f"Could not reach Vault at {self.host} ({type(exc).__name__})."
            ) from None
        unexpected = (
            f"Vault at {self.host} returned an unexpected response (HTTP {response.status_code})."
        )
        if response.status_code in _RETRY_STATUSES:
            raise _TransientError(unexpected)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        # Vault answers HTTP 200 even for errors, so only the payload tells them apart.
        if not isinstance(payload, dict) or "responseStatus" not in payload:
            raise VeevaError(unexpected)
        if payload["responseStatus"] not in {"SUCCESS", "WARNING"}:
            raise _error_from(payload)
        return payload

    def query(self, vql: str) -> Iterator[dict[str, Any]]:
        """Run a VQL query and yield every row across pages."""
        payload = self._send("POST", f"{self._prefix}/query", data={"q": vql})
        while True:
            yield from payload.get("data") or []
            next_page = (payload.get("responseDetails") or {}).get("next_page")
            if not next_page:
                return
            parts = urlsplit(str(next_page))
            if parts.hostname not in (None, self.host) or not parts.path.startswith("/api/"):
                raise VeevaError("Vault returned a next page on a different host.")
            payload = self._send("POST", f"{parts.path}?{parts.query}")

    def objects(self) -> list[ObjectSummary]:
        """List every object in the Vault, sorted by label."""
        raw = self._send("GET", f"{self._prefix}/metadata/vobjects")
        found = [
            ObjectSummary(
                name=str(item["name"]),
                label=str(item.get("label") or item["name"]),
                active=_is_active(item),
                custom=_is_custom(item),
            )
            for item in raw.get("objects") or []
            if item.get("name")
        ]
        return sorted(found, key=lambda item: (item.label.casefold(), item.name))

    def object_types(self) -> dict[str, tuple[ObjectType, ...]]:
        """Return the types of every object, by object name."""
        raw = self._send("GET", f"{self._prefix}/configuration/Objecttype")
        found: dict[str, tuple[ObjectType, ...]] = {}
        for item in raw.get("data") or []:
            if item.get("name") and item.get("object"):
                owner = str(item["object"])
                found[owner] = (*found.get(owner, ()), _parse_type(item))
        return found

    def permissions(self, object_name: str) -> dict[str, bool]:
        """Return what this user may do with an object, such as ``{"create": True}``."""
        name = f"object.{vql_name(object_name)}.object_actions"
        raw = self._send(
            "GET",
            f"{self._prefix}/objects/users/me/permissions",
            params={"filter": f"name__v::{name}"},
        )
        for item in raw.get("data") or []:
            if item.get("name__v") == name:
                return {str(k): bool(v) for k, v in (item.get("permissions") or {}).items()}
        return {}

    def describe(self, object_name: str) -> VaultObject:
        """Read an object's fields and outbound references."""
        raw = self._send("GET", f"{self._prefix}/metadata/vobjects/{vql_name(object_name)}")
        meta = raw.get("object") or {}
        references: dict[str, tuple[str, ...]] = {}
        for rel in meta.get("relationships") or []:
            target = (rel.get("object") or {}).get("name")
            if target and rel.get("field") and rel.get("relationship_type") != "reference_inbound":
                references[target] = (*references.get(target, ()), str(rel["field"]))
        return VaultObject(
            name=object_name,
            fields={f["name"]: _parse_field(f) for f in meta.get("fields") or [] if f.get("name")},
            references=references,
            label=str(meta.get("label") or object_name),
        )

    def picklist(self, name: str) -> dict[str, str]:
        """Return a picklist's active values as ``{name: label}``."""
        raw = self._send("GET", f"{self._prefix}/objects/picklists/{vql_name(name)}")
        return {
            str(v["name"]): str(v.get("label") or v["name"])
            for v in raw.get("picklistValues") or []
        }

    def upsert(
        self, object_name: str, key_field: str, rows: Sequence[Mapping[str, Any]]
    ) -> list[RowResult]:
        """Create records keyed on a unique field, so a repeated request cannot duplicate."""
        return self._write("POST", object_name, rows, {"idParam": vql_name(key_field)})

    def update(self, object_name: str, rows: Sequence[Mapping[str, Any]]) -> list[RowResult]:
        """Update records addressed by their Vault ``id``."""
        return self._write("PUT", object_name, rows, None)

    def _write(
        self,
        method: str,
        object_name: str,
        rows: Sequence[Mapping[str, Any]],
        params: dict[str, str] | None,
    ) -> list[RowResult]:
        if len(rows) > MAX_BATCH_SIZE:
            raise ValueError(f"Vault accepts at most {MAX_BATCH_SIZE} rows per request.")
        payload = self._send(
            method,
            f"{self._prefix}/vobjects/{vql_name(object_name)}",
            params=params,
            json=[dict(row) for row in rows],
        )
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != len(rows):
            raise VeevaError("Vault's bulk response does not match the rows that were sent.")
        results: list[RowResult] = []
        for item in data:
            if item.get("responseStatus") in {"SUCCESS", "WARNING"}:
                record_id = (item.get("data") or {}).get("id")
                results.append(RowResult(ok=True, record_id=str(record_id) if record_id else None))
            else:
                err = _error_from(item)
                results.append(RowResult(ok=False, error=f"{err.error_type}: {err.vault_message}"))
        return results
