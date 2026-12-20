# Pluggable persistent CredentialStore (OS keyring and encrypted vault)

## Status

Accepted: supersedes the deferral paragraph in
[ADR-0005](0005-authentication-and-credential-capabilities.md) regarding OS keyring
integration and encrypted on-disk persistence.

## Decision

Introduce a pluggable persistent {py:class}`~imednet.auth.CredentialStore` protocol extending
{py:class}`~imednet.auth.CredentialSource` with `set_credentials`, `clear`, and redacted
`__repr__`. Keep {py:class}`~imednet.auth.MemoryCredentialStore` compatible with the protocol.

Provide two optional persistent backends without adding new core runtime dependencies:

1. {py:class}`~imednet.auth.KeyringCredentialStore` backed by the optional `imednet[keyring]`
   extra for desktop workstations with a native OS keyring service.
2. {py:class}`~imednet.auth.EncryptedFileCredentialStore` backed by the optional `imednet[crypto]`
   extra using `cryptography.fernet.Fernet` (direct key via `IMEDNET_VAULT_KEY` or PBKDF2-HMAC-SHA256
   derived key via `IMEDNET_VAULT_PASSPHRASE`) on an atomically written `0600` file inside a `0700`
   user config directory for headless Linux and container environments.

Provide {py:func}`~imednet.auth.resolve_credential_store` (`IMEDNET_CREDENTIAL_BACKEND` in
`auto | keyring | vault | none`). In `auto` mode, explicit vault intent is evaluated before OS
keyring availability: passing `vault_path`, `vault_key`, or `vault_passphrase` directly, setting
non-empty `IMEDNET_VAULT_KEY` or `IMEDNET_VAULT_PASSPHRASE`, or pointing `IMEDNET_VAULT_PATH` to an
existing file on disk selects {py:class}`~imednet.auth.EncryptedFileCredentialStore` and fails fast
with {py:class}`~imednet.errors.ConfigurationError` (with `imednet[crypto]` installation guidance)
when `cryptography` is unavailable. When no explicit vault intent is active (including when
`IMEDNET_VAULT_PATH` points to a non-existent file without unlock material), `auto` selects the OS
keyring when operational and falls back to the encrypted local vault when present on disk or
requested for writing (`for_write=True`). Explicit `keyring`, `vault`, and `none` values always
override `auto` heuristics. Backend lookup failures fail closed with a generic
{py:class}`~imednet.errors.ConfigurationError` and `cause_type`, preserving ADR-0005 redaction
guarantees.

Preserve ADR-0005 precedence in {py:func}`~imednet.config.load_config` with persistent stored
credentials as the fourth and lowest-priority tier:

1. Explicit function arguments (empty values still suppress fallback).
2. Caller-provided `CredentialSource` snapshot.
3. `IMEDNET_*` environment variables (and opt-in `.env` loading in the CLI).
4. Persistent `CredentialStore` (consulted only when higher tiers did not satisfy credentials, and
   never injecting a stored OIDC token when higher tiers supplied API/security keys).

Add `imednet auth login`, `imednet auth logout`, and `imednet auth status` CLI subcommands, update
missing-credential recovery hints to mention `imednet auth login`, and register store-resolved
credentials in `cli_secret_context()` so CLI error handlers and argument sanitizers scrub them
alongside `IMEDNET_CONFIG_ENCRYPTION_KEY`, `IMEDNET_ENCRYPTION_KEY`, `IMEDNET_OIDC_PUBLIC_KEY`,
`IMEDNET_VAULT_KEY`, and `IMEDNET_VAULT_PASSPHRASE`. Non-interactive sessions never hang on keyring
or passphrase prompts.

## Validation

Unit and integration tests verify protocol conformance, OS keyring and `0600` encrypted vault CRUD,
fail-closed lookup redaction, four-tier precedence, CLI `auth` subcommands (human and JSON outputs),
non-interactive fast failure, runtime secret scrubbing, payload redaction for encryption/signing/OIDC
keys, and hardened setup wizard `.env` handling.
