Configuration
=============

.. index::
   ! settings
   ! environment variables

The SDK and CLI read settings from explicit arguments, caller credential sources,
shell environment variables, named profiles stored in ``~/.imednet/config.toml``,
persistent credential stores (OS keyring or encrypted local vault, filled by
``imednet auth login``), and scoped ``.env`` fallback files loaded automatically
by the CLI. Profiles and credential stores need the
:ref:`source install <install-from-source>`.

Environment Variables
---------------------

.. list-table::
   :header-rows: 1
   :widths: 25 50 15

   * - Variable
     - Description
     - Default
   * - IMEDNET_API_KEY
     - API key used for authentication.
     - None
   * - IMEDNET_SECURITY_KEY
     - Security key used for authentication.
     - None
   * - IMEDNET_OIDC_TOKEN
     - Optional OIDC bearer token used instead of API/security key pairs (takes precedence over static keys).
     - None
   * - IMEDNET_OIDC_PUBLIC_KEY
     - Optional PEM public key (or symmetric key when a symmetric algorithm is explicitly configured) used by ``OIDCAuth`` to verify JWT signatures.
     - None
   * - IMEDNET_OIDC_JWKS_URL
     - Optional HTTPS JWKS endpoint URL used by ``OIDCAuth`` to fetch asymmetric verification keys.
     - None
   * - IMEDNET_OIDC_AUDIENCE
     - Optional expected JWT ``aud`` claim enforced by ``OIDCAuth``.
     - None
   * - IMEDNET_OIDC_ALGORITHMS
     - Optional comma-separated list of allowed JWS signing algorithms enforced by ``OIDCAuth`` (defaults to asymmetric ``RS*``, ``PS*``, ``ES*``, and ``EdDSA`` algorithms).
     - None
   * - IMEDNET_OIDC_ISSUER
     - Optional expected JWT ``iss`` claim enforced by ``OIDCAuth``.
     - None
   * - IMEDNET_CREDENTIAL_BACKEND
     - Credential store backend for ``imednet auth`` commands and automatic credential fallback (``auto``, ``keyring``, ``vault``, or ``none``). In ``auto`` mode, explicit vault arguments (``--vault-path``, ``--vault-key``, ``--vault-passphrase``) or active vault environment variables (non-empty ``IMEDNET_VAULT_KEY`` or ``IMEDNET_VAULT_PASSPHRASE``, or ``IMEDNET_VAULT_PATH`` pointing to an existing file) select ``EncryptedFileCredentialStore`` ahead of the OS keyring and fail fast if ``imednet[crypto]`` is not installed; otherwise ``auto`` prefers the OS keyring when available and falls back to the encrypted vault when present on disk or writing. Explicit ``keyring``, ``vault``, or ``none`` overrides ``auto`` heuristics.
     - ``auto``
   * - IMEDNET_VAULT_PATH
     - Filesystem path for ``EncryptedFileCredentialStore`` encrypted local credential vault. In ``auto`` mode, pointing this variable at an existing file selects the encrypted vault ahead of the OS keyring; a non-existent path without unlock material preserves keyring-first selection.
     - ``~/.config/imednet/credentials.enc``
   * - IMEDNET_VAULT_KEY
     - Fernet encryption key used by ``EncryptedFileCredentialStore`` to encrypt and decrypt stored credentials at rest. When non-empty in ``auto`` mode, selects the encrypted vault ahead of the OS keyring.
     - None
   * - IMEDNET_VAULT_PASSPHRASE
     - Passphrase used by ``EncryptedFileCredentialStore`` to derive a Fernet key via PBKDF2-HMAC-SHA256 when ``IMEDNET_VAULT_KEY`` is unset. When non-empty in ``auto`` mode, selects the encrypted vault ahead of the OS keyring.
     - None
   * - IMEDNET_SIMULATION_MODE
     - Set to ``true`` / ``1`` (or pass ``--simulation``) to run offline against ``SimulationTransport``.
     - ``false``
   * - IMEDNET_BASE_URL
     - Optional base URL for private Mednet EDC deployments (also scopes dynamic ``ConfigVersionStore`` host directories).
     - ``https://edc.prod.imednetapi.com``
   * - IMEDNET_TIMEOUT
     - HTTP request timeout in seconds for synchronous and asynchronous SDK clients.
     - ``30.0``
   * - IMEDNET_RESULT_RESOLUTION_POLICY
     - Policy governing automatic terminal ``resultUrl`` verification during job polling (``always``, ``if_result_url``, or ``never``).
     - ``if_result_url``
   * - IMEDNET_STRICT_MODE
     - Enable strict SDK response-drift validation when parsing API payloads and untyped primitives.
     - ``false``
   * - IMEDNET_STRICT_CDASH
     - Enable the opt-in local CDASH/SDTM naming-prefix heuristic on ``MappingRule`` and ``StudyConfiguration``.
     - ``false``
   * - IMEDNET_CONFIG_ENCRYPTION_KEY
     - Optional dedicated Fernet key or passphrase used by ``ConfigVersionStore`` to encrypt and decrypt ``StudyConfiguration`` payloads at rest (takes precedence over ``IMEDNET_ENCRYPTION_KEY`` and the dedicated ``0600`` local key-ring file).
     - None
   * - IMEDNET_ENCRYPTION_KEY
     - Optional Fernet key or passphrase used by ``ConfigVersionStore`` to encrypt and decrypt ``StudyConfiguration`` payloads at rest when ``IMEDNET_CONFIG_ENCRYPTION_KEY`` is unset (overrides the dedicated ``0600`` local key-ring file).
     - None
   * - IMEDNET_LEGACY_ENCRYPTION_KEYS
     - Optional comma- or newline-delimited list of retired Fernet keys or passphrases appended to the read-only ``MultiFernet`` legacy decryption fallback chain in ``ConfigVersionStore`` (never used to encrypt new commits).
     - None
   * - IMEDNET_CONFIG_DB_PATH
     - Base SQLite ledger path for ``ConfigVersionStore`` prior to dynamic host and ``Study`` directory scoping.
     - ``~/.imednet/config_versions.sqlite3``
   * - IMEDNET_WORKFLOW_LEDGER_PATH
     - Filesystem path for ``FileStateProvider`` / ``ExtractionStateLedger`` incremental high-water mark checkpoints.
     - ``.imednet_workflow_state.json``
   * - IMEDNET_TRIAGE_DB_PATH
     - Base SQLite database path for ``TriageStore`` operational ``Query`` triage state in ``imednet-workflows`` prior to dynamic origin directory scoping.
     - ``~/.imednet/triage.sqlite3``
   * - IMEDNET_AUDIT_LAKEHOUSE_DB_PATH
     - Explicit DuckDB file path (or ``:memory:``) used by ``imednet workflows ingest-revisions`` when ``--db-path`` is omitted, bypassing dynamic origin directory scoping.
     - ``~/.imednet/<origin>/audit_lakehouse.duckdb`` (or ``~/.imednet/simulation/audit_lakehouse.duckdb`` in simulation mode)
   * - IMEDNET_CONFIG_FILE
     - Optional filesystem path to the canonical unified TOML profile registry and active study configuration file shared by the SDK, core CLI, and ``imednet tui``.
     - ``~/.imednet/config.toml`` (or ``$XDG_CONFIG_HOME/imednet/config.toml``)
   * - IMEDNET_PROFILE
     - Named profile from ``config.toml`` to activate for CLI, SDK, and ``imednet tui`` configuration resolution.
     - ``active_profile`` in ``config.toml``
   * - IMEDNET_PROFILES_FILE
     - **Deprecated.** Optional filesystem path to a legacy read-only ``profiles.toml`` fallback file (plaintext secrets are rejected). Migrate profiles to ``config.toml`` with ``imednet profile add``.
     - ``~/.config/imednet/profiles.toml`` (or ``$XDG_CONFIG_HOME/imednet/profiles.toml``)
   * - IMEDNET_SESSION_FILE
     - Optional filesystem path to the owner-only (``0600``) JSON session state file used for transient ``imednet-tui`` runtime continuity (such as recent non-PHI batch IDs); active profile and ``Study`` selection are read from ``config.toml`` first.
     - ``~/.local/state/imednet/session.json`` (or ``$XDG_STATE_HOME/imednet/session.json``)
   * - IMEDNET_CLI_OUTPUT_FORMAT
     - Default output format (``table``, ``json``, or ``csv``) for ``imednet`` CLI commands when ``--format`` is omitted.
     - ``table``
   * - IMEDNET_HIGH_CONTRAST
     - Set to ``1`` / ``true`` to enable WCAG AAA high-contrast rendering in CLI tables and the ``imednet-tui`` terminal dashboard.
     - ``false``
   * - IMEDNET_NON_INTERACTIVE
     - Set to ``1`` / ``true`` to suppress interactive prompts and spinners in automated CI/CD shells.
     - ``false``
   * - IMEDNET_SQL_CONNECTION_STRING
     - Database connection string for ``imednet export sql`` when ``--connection-string-stdin`` is not used (preferred over passing the connection string as a positional CLI argument).
     - None
   * - IMEDNET_MONGODB_URI
     - Connection URI for ``imednet export mongodb`` when ``--uri-stdin`` is not used (preferred over passing the URI as a positional CLI argument).
     - None
   * - IMEDNET_NEO4J_PASSWORD
     - Password for ``imednet export neo4j`` when ``--password-stdin`` is not used (preferred over passing the password as a positional CLI argument).
     - None
   * - IMEDNET_SNOWFLAKE_PASSWORD
     - Password for ``imednet export snowflake`` when ``--password-stdin`` is not used (preferred over passing the password as a positional CLI argument).
     - None
   * - IMEDNET_VEEVA_ACCESS_TOKEN
     - Veeva Vault access token for ``imednet veeva`` and the TUI Vault screen. Used before the user name and password when no profile-scoped stored credential is found. See :doc:`/how-to/veeva_vault`.
     - None
   * - IMEDNET_VEEVA_USERNAME
     - Veeva Vault user name, used with ``IMEDNET_VEEVA_PASSWORD``.
     - None
   * - IMEDNET_VEEVA_PASSWORD
     - Veeva Vault password. When unset and no profile-scoped stored credential is found, the CLI and TUI prompt for it.
     - None
   * - IMEDNET_VEEVA_VAULT_PATH
     - Filesystem path for ``EncryptedFileVeevaCredentialStore`` encrypted local Veeva Vault credential file (used by ``imednet veeva auth`` and profile-scoped Veeva credential resolution). In ``auto`` mode, pointing this variable at an existing file selects the encrypted vault ahead of the OS keyring; a non-existent path without unlock material preserves keyring-first selection.
     - ``~/.config/imednet/veeva-credentials.enc``
   * - IMEDNET_OPENAPI_PATH
     - Optional filesystem path to an OpenAPI contract JSON override loaded by ``ModelEngine``.
     - None
   * - IMEDNET_POSTMAN_PATH
     - Optional filesystem path to a Postman collection JSON override loaded by ``ModelEngine``.
     - None
   * - IMEDNET_STUDY_KEY
     - Default ``Study`` identifier used by both the SDK and CLI when no explicit ``study_key`` or ``study_context(...)`` is active.
     - None
   * - IMEDNET_RUN_E2E
     - Set to ``1`` to enable end-to-end tests that hit a live environment.
     - None
   * - IMEDNET_BATCH_ID
     - Batch identifier used by ``Job`` polling tests. Created automatically if unset.
     - None
   * - IMEDNET_FORM_KEY
     - ``Form`` key for ``Record``-creation tests. If unset, the first ``Form`` is used.
     - None
   * - IMEDNET_ALLOW_MUTATION
     - Set to ``1`` to allow workflow tests that submit data.
     - None

Named Profiles (config.toml)
----------------------------

For multi-study and multi-environment workflows across the SDK, core CLI, and
``imednet tui``, store named profiles and active study selection in the single
canonical registry ``~/.imednet/config.toml`` (override with ``IMEDNET_CONFIG_FILE``
or ``$XDG_CONFIG_HOME/imednet/config.toml``):

.. code-block:: toml

    active_profile = "uat"

    [profiles.uat]
    base_url = "https://edc.uat.imednetapi.com"
    environment = "UAT"
    auth_mode = "api_key"
    study_key = "STUDY_001"
    env_file = "~/.imednet/uat.env"
    api_key_env = "UAT_API_KEY"  # pragma: allowlist secret
    security_key_env = "UAT_SECURITY_KEY"
    timeout = 30.0
    strict_mode = false
    simulation_mode = false
    result_resolution_policy = "if_result_url"

    [profiles.demo]
    simulation_mode = true
    study_key = "DEMO-STUDY"

In addition to core SDK settings (``base_url``, ``study_key``, ``timeout``,
``strict_mode``, ``simulation_mode``, and ``result_resolution_policy``),
``config.toml`` supports TUI and environment metadata fields: ``environment``
(``PROD``, ``UAT``, ``STAGING``, or ``SIM``), ``auth_mode`` (``api_key``,
``oidc``, or ``sim``), ``env_file``, custom ``api_key_env`` /
``security_key_env`` / ``oidc_token_env`` / ``oidc_public_key_env`` variable
names, and OIDC verification fields (``oidc_issuer``, ``oidc_audience``,
``oidc_jwks_url``, ``oidc_algorithms``, and ``oidc_leeway``). When a named
profile is selected, ``load_config()`` resolves OIDC verification strictly from
that profile (and its declared ``oidc_public_key_env`` variable) without
inheriting ambient ``IMEDNET_OIDC_*`` environment variables; unprofiled loads
retain ``OIDCVerificationConfig.from_env()`` fallback. Legacy plaintext ``api_key``,
``security_key``, and ``oidc_token`` fields are read-only and deprecated; store
per-profile credentials in the OS keyring or encrypted local vault with
``imednet auth login --profile <name>``.

.. note::

   Legacy ``~/.config/imednet/profiles.toml`` files (and ``IMEDNET_PROFILES_FILE``)
   are **deprecated**. ``imednet tui`` reads ``config.toml`` first and falls back
   read-only to ``profiles.toml`` with a deprecation warning while enforcing strict
   plaintext-secret rejection on legacy ``profiles.toml`` files.

Manage profiles, credentials, and active studies from the CLI, then launch the TUI
directly against the same profile:

.. code-block:: bash

    imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use
    imednet profile add uat --base-url https://edc.uat.imednetapi.com --study-key STUDY_001
    imednet profile list
    imednet profile show demo
    imednet auth login
    imednet studies use STUDY_002
    imednet studies status
    imednet studies clear
    imednet profile clear
    imednet --profile prod studies list
    imednet tui --profile demo
    imednet tui  # uses active_profile and study_key from config.toml

Or initialize isolated SDK clients in Python:

.. code-block:: python

    from imednet import AsyncImednetSDK, ImednetSDK

    sdk = ImednetSDK.from_profile("uat")
    async_sdk = AsyncImednetSDK.from_profile("prod")

Configuration precedence (highest to lowest):

1. Explicit arguments passed to ``load_config()``, ``ImednetSDK(...)``, or CLI flags.
2. Caller-owned ``credential_source``.
3. Shell ``IMEDNET_*`` environment variables (including ``IMEDNET_PROFILE`` and ``IMEDNET_STUDY_KEY``).
4. Selected TOML profile and active study in ``config.toml``.
5. Persistent :class:`~imednet.auth.CredentialStore` (OS keyring or encrypted local vault, filled by ``imednet auth login``).
6. Scoped ``.env`` fallback loaded automatically by the CLI (ignored for credentials and ``base_url`` when a named profile is active).
7. Built-in defaults.


Using a .env File
-----------------

You can create a ``.env`` file in the project root to store these variables.
A template is provided in ``.env.example``::

    cp .env.example .env

Edit the file to add your keys::

    IMEDNET_API_KEY=your_api_key
    IMEDNET_SECURITY_KEY=your_security_key
    IMEDNET_BASE_URL=https://edc.prod.imednetapi.com

The CLI loads this file automatically into a scoped lower-priority fallback tier
below shell environment variables, named profiles (``--profile``,
``IMEDNET_PROFILE``, or ``active_profile``), and persistent credential stores,
without mutating ``os.environ``. Ambient ``.env`` credentials and
``IMEDNET_BASE_URL`` values are ignored whenever a named profile is active, and
``imednet auth status`` reports ``dotenv`` as a distinct source when ``.env``
supplies credentials. Other scripts can call ``dotenv.load_dotenv()`` or
:func:`imednet.config.dotenv_fallback_context` to mimic this behaviour.

Alternatively, run the interactive setup wizard to store live credentials in the
persistent :class:`~imednet.auth.CredentialStore` via ``imednet auth login``
(with ``.env`` ``0600`` fallback), optionally create an active named profile via
``imednet profile add``, or configure offline simulation mode:

.. code-block:: bash

    bash scripts/wizards/setup-imednet-env.sh


Parsing Values
--------------

When reading environment variables or other untyped values, use helpers from
:mod:`imednet.utils.validators` such as
:func:`imednet.utils.validators.parse_bool`,
:func:`imednet.utils.validators.parse_datetime`,
:func:`imednet.utils.validators.parse_int_or_default`,
:func:`imednet.utils.validators.parse_str_or_default`,
:func:`imednet.utils.validators.parse_list_or_default`, and
:func:`imednet.utils.validators.parse_dict_or_default`.

.. testcode::

   from imednet.utils.validators import (
       parse_bool,
       parse_datetime,
       parse_int_or_default,
       parse_str_or_default,
       parse_list_or_default,
       parse_dict_or_default,
   )
   print(parse_bool("yes"))
   print(parse_datetime("2020-01-01T00:00:00Z", strict=True).year)
   print(parse_int_or_default("bad", default=5))
   print(repr(parse_str_or_default(1.23)))
   print(parse_list_or_default("x"))
   print(parse_dict_or_default(None))

.. testoutput::

   True
   2020
   5
   '1.23'
   ['x']
   {}

Troubleshooting
---------------

**Missing required environment variable(s)**

If you see an error like ``Error: IMEDNET_API_KEY and IMEDNET_SECURITY_KEY environment variables must be set.`` (or ``Error: IMEDNET_SECURITY_KEY environment variable must be set`` / ``Error: IMEDNET_API_KEY environment variable must be set`` when only one key of the pair is configured) or an "Unauthorized" API error, ensure you have set these variables (or ``IMEDNET_OIDC_TOKEN``) in your shell or in a ``.env`` file in the directory where you run the script, or pass ``--simulation`` to run against offline synthetic data. See `Using a .env File`_ for details, or consult :doc:`/how-to/troubleshooting` for HTTP, rate-limit, validation, batch, and async lifecycle errors.

Mapping-name validation
------------------------

``IMEDNET_STRICT_CDASH`` enables the opt-in local mapping-name/prefix heuristic
for MappingRule and StudyConfiguration. It defaults to false and is independent
of SDK response-drift ``IMEDNET_STRICT_MODE``. Per-configuration ``strictCdash``
and its local ``strict``/``strictMode`` flags also enable this heuristic. These
checks do not establish complete CDISC conformance; see
:doc:`/how-to/record_mapping` for transformation and evidence boundaries.
