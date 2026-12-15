# Pluggable credential store with OS keyring and encrypted vault fallback

## Status

Accepted. Supersedes the OS keyring and encrypted persistence deferral paragraph in
ADR-0005 (`docs/adr/0005-authentication-and-credential-capabilities.md`).

## Decision

Extend {py:class}`~imednet.auth.credentials.CredentialSource` with a persistent
{py:class}`~imednet.auth.credentials.CredentialStore` protocol supporting
`set_credentials`, `clear`, and redacted `__repr__`, while keeping
{py:class}`~imednet.auth.credentials.MemoryCredentialStore` fully compatible.

Provide two optional persistent backends in `packages/core/src/imednet/auth/stores.py`
without adding runtime dependencies to base `imednet`:

- {py:class}`~imednet.auth.stores.KeyringCredentialStore` backed by the optional
  `keyring` extra (`imednet[keyring]`) for native macOS, Windows, and desktop Linux
  credential storage.
- {py:class}`~imednet.auth.stores.EncryptedFileCredentialStore` backed by the optional
  `crypto` extra (`imednet[crypto]`) using `cryptography.fernet.Fernet` (with
  PBKDF2-HMAC-SHA256 key derivation for passphrases and direct key support for 32-byte
  Fernet keys) written atomically to a `0600` vault file in the user config directory
  (`~/.config/imednet/credentials.vault` or `IMEDNET_CREDENTIAL_VAULT_PATH`).

Resolve the persistent backend via {py:func}`~imednet.auth.stores.resolve_credential_store`
using `IMEDNET_CREDENTIAL_BACKEND` (`auto`, `keyring`, `vault`, or `none`). In `auto`
mode, prefer an available OS keyring and fall back to the encrypted local vault when
requested or present on disk. Backend lookup failures fail closed with a generic
`ConfigurationError` carrying `cause_type`, matching ADR-0005.

Preserve ADR-0005 credential precedence in {py:func}`~imednet.config.load_config`:
explicit arguments take priority over caller-provided `CredentialSource`, which takes
priority over `IMEDNET_*` environment variables (and CLI-preloaded `.env`), which take
priority over persistent stored credentials. When a complete credential set is already
supplied by higher-precedence inputs, persistent stores are not consulted so automated
CI jobs and Airflow connections remain deterministic and never prompt.

Expose `imednet auth login`, `imednet auth status`, and `imednet auth logout` in the
CLI. Interactive prompts require a TTY and mask secret entry; non-interactive sessions
never hang on keyring or vault prompts. Register store-resolved credentials in
`cli_secret_context()` and include `IMEDNET_CONFIG_ENCRYPTION_KEY`,
`IMEDNET_ENCRYPTION_KEY`, `IMEDNET_OIDC_PUBLIC_KEY`, and `IMEDNET_VAULT_KEY` across
CLI error sanitizers and payload redactors.

## Validation

Unit and integration tests verify `imednet auth login`, `imednet auth status`, and
`imednet auth logout` against both keyring and encrypted `0600` vault backends, 4-tier
precedence in `load_config`, fail-closed lookup errors, non-interactive safety,
redaction of encryption/OIDC/vault keys and runtime secrets, and hardened
`scripts/wizards/setup-imednet-env.sh` behavior.
