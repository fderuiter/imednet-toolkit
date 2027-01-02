# Changelog

## [2.3.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v2.2.0...imednet-v2.3.0) (2027-01-02)


### Features

* **auth:** add lazy CredentialSource token refresh to OIDCAuth and config_file to SDK ([#2585](https://github.com/fderuiter/imednet-toolkit/issues/2585)) ([6d9838d](https://github.com/fderuiter/imednet-toolkit/commit/6d9838db5567c427fea1e22f8b4fde3e7634356b))
* **cli:** add PROD confirmation guardrail with --confirm-prod override ([#2586](https://github.com/fderuiter/imednet-toolkit/issues/2586)) ([ab1a7d2](https://github.com/fderuiter/imednet-toolkit/commit/ab1a7d24720aed92013e15953892189cf2ad9e16))
* **cli:** add secure credential inputs and redaction for SQL and MongoDB exports ([#2505](https://github.com/fderuiter/imednet-toolkit/issues/2505)) ([a0bb824](https://github.com/fderuiter/imednet-toolkit/commit/a0bb824bf32c79aaae25b83bd742e7986f9d3d7f))
* **cli:** add symmetric status and clear commands for studies and profile ([#2564](https://github.com/fderuiter/imednet-toolkit/issues/2564)) ([bf6a5c9](https://github.com/fderuiter/imednet-toolkit/commit/bf6a5c92e490e1a063e731ae537e489ad6e79682))
* **config:** unify profile credential resolution across CLI, SDK, TUI, and auth status ([#2544](https://github.com/fderuiter/imednet-toolkit/issues/2544)) ([ea2070b](https://github.com/fderuiter/imednet-toolkit/commit/ea2070b216a45e06a54e2f53d4fec0dfe5733982))
* **deps:** support pandas 3, DuckDB 2, PyArrow 26 and HTTPX 0.29 ([#2560](https://github.com/fderuiter/imednet-toolkit/issues/2560)) ([d7200c1](https://github.com/fderuiter/imednet-toolkit/commit/d7200c10d665411beec39b3a40579f9609652985))
* **profiles:** add core tier validation, CLI environment flag, and audit display ([#2555](https://github.com/fderuiter/imednet-toolkit/issues/2555)) ([2173de3](https://github.com/fderuiter/imednet-toolkit/commit/2173de3eb5ffbdbb87d391080037c61576877d14))
* **profiles:** surface credential store status in profile show and list ([#2561](https://github.com/fderuiter/imednet-toolkit/issues/2561)) ([10947cc](https://github.com/fderuiter/imednet-toolkit/commit/10947cc4357f18c8a67967ec19be8c24d187eb0e))
* **tui:** add interactive encrypted vault unlock with background decryption ([#2589](https://github.com/fderuiter/imednet-toolkit/issues/2589)) ([9d66ae5](https://github.com/fderuiter/imednet-toolkit/commit/9d66ae564b24575eda86900ef3b70f3bd39561ef))
* **veeva:** add profile-scoped Veeva credential store and auth CLI ([#2593](https://github.com/fderuiter/imednet-toolkit/issues/2593)) ([cc224e3](https://github.com/fderuiter/imednet-toolkit/commit/cc224e32b0f668092f1b44af96de901bd636b6aa))
* **workflows:** add experimental Veeva Vault connector ([#2541](https://github.com/fderuiter/imednet-toolkit/issues/2541)) ([17b6c37](https://github.com/fderuiter/imednet-toolkit/commit/17b6c37fa321a582bc116faa7721d82a41e689b4))


### Bug Fixes

* **airflow:** scope non-default connection checkpoints via variable profiles and stream names ([#2546](https://github.com/fderuiter/imednet-toolkit/issues/2546)) ([6ee079d](https://github.com/fderuiter/imednet-toolkit/commit/6ee079d47deb0f9aacf19c44be4315b42377625f))
* **auth:** add vault file locking and preserve envelope KDF on write ([#2539](https://github.com/fderuiter/imednet-toolkit/issues/2539)) ([cca1f95](https://github.com/fderuiter/imednet-toolkit/commit/cca1f9591fd22a08bd41a62491fe17b5c8c9e2d6))
* **auth:** guard dotted find_spec probes against missing parent packages ([#2515](https://github.com/fderuiter/imednet-toolkit/issues/2515)) ([3538193](https://github.com/fderuiter/imednet-toolkit/commit/3538193fd46fa350bc92cefa0324694978044d4d))
* **auth:** prefer explicit vault intent in auto credential store resolution ([#2509](https://github.com/fderuiter/imednet-toolkit/issues/2509)) ([a7d6404](https://github.com/fderuiter/imednet-toolkit/commit/a7d64047a9080de22d50d6b971de03713b191560))
* **auth:** require unlock for v2 vault clear and add logout unlock controls ([#2516](https://github.com/fderuiter/imednet-toolkit/issues/2516)) ([b2ce210](https://github.com/fderuiter/imednet-toolkit/commit/b2ce210c8069fe0d518f415cea6c26bd7c36f1b8))
* **auth:** restrict vault parent directory chmod to new or default directories ([#2521](https://github.com/fderuiter/imednet-toolkit/issues/2521)) ([9e8dbe2](https://github.com/fderuiter/imednet-toolkit/commit/9e8dbe248e6ba845501cec860dac71a8de3f3982))
* **auth:** surface profile errors and resolve env-backed profiles in auth status ([#2510](https://github.com/fderuiter/imednet-toolkit/issues/2510)) ([f0cc518](https://github.com/fderuiter/imednet-toolkit/commit/f0cc518cd30dfdcd9a10654135c26215bb1fdfb9))
* **cdisc:** fix ODM item-group upserts, signature retention, and annotation SeqNum ([#2569](https://github.com/fderuiter/imednet-toolkit/issues/2569)) ([cd332a1](https://github.com/fderuiter/imednet-toolkit/commit/cd332a123ec2a24e34530c1d3d6cd9a00581841d))
* **cdisc:** use symmetric type widening in Dataset-JSON merges ([#2567](https://github.com/fderuiter/imednet-toolkit/issues/2567)) ([5da9aa8](https://github.com/fderuiter/imednet-toolkit/commit/5da9aa82afb14181900f7b6d2669d7407dcfc5a2))
* **cli:** add stdin secret flags, env fallback, and warnings to auth login and profile add ([#2522](https://github.com/fderuiter/imednet-toolkit/issues/2522)) ([04944b7](https://github.com/fderuiter/imednet-toolkit/commit/04944b71c0c28dd2eae88788c023d3c4643f7cd5))
* **cli:** align resolve_profile_config precedence and oidc_leeway with load_config ([#2543](https://github.com/fderuiter/imednet-toolkit/issues/2543)) ([b31456b](https://github.com/fderuiter/imednet-toolkit/commit/b31456b8aa30339bd0cfc77e45a2e982151721cc))
* **cli:** bind active profile in CLI dispatch and workflow store paths ([#2540](https://github.com/fderuiter/imednet-toolkit/issues/2540)) ([ad4c8a1](https://github.com/fderuiter/imednet-toolkit/commit/ad4c8a17a8c2a92f9e57bd4804685d938d21ac24))
* **cli:** purge profile credentials by default during profile remove ([#2548](https://github.com/fderuiter/imednet-toolkit/issues/2548)) ([bc02b28](https://github.com/fderuiter/imednet-toolkit/commit/bc02b2896357ecdb451cac953379c15592826035))
* **cli:** standardize vault unlock flags and prompts across auth and profile commands ([#2588](https://github.com/fderuiter/imednet-toolkit/issues/2588)) ([b7c0a92](https://github.com/fderuiter/imednet-toolkit/commit/b7c0a924c52fd3a9ae10a552c4fac4763e39d5f6))
* **cli:** sync SessionStateStore in studies and profile clear/remove handlers ([#2587](https://github.com/fderuiter/imednet-toolkit/issues/2587)) ([2fc4fe0](https://github.com/fderuiter/imednet-toolkit/commit/2fc4fe088cee0a9da608f8d25a0742af5969fe05))
* **cli:** validate credential backend before secret prompts in auth login ([#2520](https://github.com/fderuiter/imednet-toolkit/issues/2520)) ([727c63f](https://github.com/fderuiter/imednet-toolkit/commit/727c63f5ba6f3b1df74cd991275bcfc1e8bd816f))
* **core:** forward explicit profile to state providers and scope export governance context ([#2545](https://github.com/fderuiter/imednet-toolkit/issues/2545)) ([9d06b1a](https://github.com/fderuiter/imednet-toolkit/commit/9d06b1a875fb9ea490b73d7fd2654d6f22760b71))
* **core:** guard parent directory chmod in config and session saves ([#2595](https://github.com/fderuiter/imednet-toolkit/issues/2595)) ([0d6a6b4](https://github.com/fderuiter/imednet-toolkit/commit/0d6a6b40d4829f7595272205c72e1e472116d285))
* **odm:** filter delta Remove nodes inline during Snapshot merge and counting ([#2573](https://github.com/fderuiter/imednet-toolkit/issues/2573)) ([ae60924](https://github.com/fderuiter/imednet-toolkit/commit/ae609241200a15d73dd50e02053eecae8c56b087))
* **orchestration:** preserve profile context, cache and close resolved SDKs, and validate origins ([#2566](https://github.com/fderuiter/imednet-toolkit/issues/2566)) ([1a63a62](https://github.com/fderuiter/imednet-toolkit/commit/1a63a623bc62dc3709871bb243837f4fa84cbdea))
* **parquet:** consolidate Hive pruning into single per-file pass with schema inspection ([#2571](https://github.com/fderuiter/imednet-toolkit/issues/2571)) ([d2ed15c](https://github.com/fderuiter/imednet-toolkit/commit/d2ed15cdf078c10ddf5e7dca595be3c7ea466e2b))
* **profiles:** enforce strict profile-scoped study key resolution ([#2507](https://github.com/fderuiter/imednet-toolkit/issues/2507)) ([3101406](https://github.com/fderuiter/imednet-toolkit/commit/310140635e0d16965e7caaed472d0385185e25ff))
* **profiles:** unify study key fallback under a profile-aware resolver ([#2542](https://github.com/fderuiter/imednet-toolkit/issues/2542)) ([4e4957e](https://github.com/fderuiter/imednet-toolkit/commit/4e4957e8b772048dc4992e0a801121a938eb4ad9))
* **sdk:** unify SDK context entry via ExitStack and SDK-aware profile binding ([#2508](https://github.com/fderuiter/imednet-toolkit/issues/2508)) ([3053bf6](https://github.com/fderuiter/imednet-toolkit/commit/3053bf67e5069cd6881cf0d09b298acd3494cbe5))
* **sdtm:** normalize deduplication keys and partial date year parsing ([#2570](https://github.com/fderuiter/imednet-toolkit/issues/2570)) ([100f931](https://github.com/fderuiter/imednet-toolkit/commit/100f931e76aa318a641daf96114ed4cdf2c41976))


### Performance Improvements

* **export:** gate manifest hashing and cache tabular sink schemas ([#2579](https://github.com/fderuiter/imednet-toolkit/issues/2579)) ([2140741](https://github.com/fderuiter/imednet-toolkit/commit/21407415ad8b0b2d4dfffe0ceb81800010031051))
* **export:** share preflight study metadata across orchestrator, quality gate, and CDISC sinks ([#2574](https://github.com/fderuiter/imednet-toolkit/issues/2574)) ([abed1ac](https://github.com/fderuiter/imednet-toolkit/commit/abed1ace0b69dc985050223a7d01d250859e11d8))
* **orchestration:** parallelize multi-profile study discovery with bounded concurrency ([#2598](https://github.com/fderuiter/imednet-toolkit/issues/2598)) ([748d186](https://github.com/fderuiter/imednet-toolkit/commit/748d1868c544c8f70bea2bd89c8b505761f0a480))
* **sdtm:** extract lightweight ordering keys and unify stream orderer ([#2575](https://github.com/fderuiter/imednet-toolkit/issues/2575)) ([1083dd4](https://github.com/fderuiter/imednet-toolkit/commit/1083dd461b415b92c9d5c25ddcec1f4611ac2d26))
* **subjects:** run filtered subject preflight concurrently with site validation ([#2596](https://github.com/fderuiter/imednet-toolkit/issues/2596)) ([de7a4e9](https://github.com/fderuiter/imednet-toolkit/commit/de7a4e97ac916f7ec3d62d6b16c3b8a62e76f495))

## [2.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v2.1.0...imednet-v2.2.0) (2026-12-19)


### Features

* add StudyTarget and profile directory isolation ([#2411](https://github.com/fderuiter/imednet-toolkit/issues/2411)) ([c1ac701](https://github.com/fderuiter/imednet-toolkit/commit/c1ac7010818b70d73f4d0d4c2829aa95a2980c69))
* add unified TOML profile registry and active study context ([#2416](https://github.com/fderuiter/imednet-toolkit/issues/2416)) ([4b89b93](https://github.com/fderuiter/imednet-toolkit/commit/4b89b936e47a1a30922e815bb45f3ffcb2e42c9f))
* **auth:** add frozen OIDCVerificationConfig with isolated resolution ([#2415](https://github.com/fderuiter/imednet-toolkit/issues/2415)) ([d7dcb44](https://github.com/fderuiter/imednet-toolkit/commit/d7dcb44885d4c4204d41625ebdd329724a9a53a5))
* **auth:** add pluggable CredentialStore with keyring and encrypted vault fallback ([#2408](https://github.com/fderuiter/imednet-toolkit/issues/2408)) ([eeb142d](https://github.com/fderuiter/imednet-toolkit/commit/eeb142dc0e981a059fc32c5cf3ed060cecc6a271))
* **auth:** add pluggable CredentialStore with OS keyring and encrypted vault fallback ([#2405](https://github.com/fderuiter/imednet-toolkit/issues/2405)) ([fd6d2e1](https://github.com/fderuiter/imednet-toolkit/commit/fd6d2e1c18a5978f2af90a9aafa2c7ba474d2b86))
* **auth:** add profile-scoped credential stores and v2 multi-profile vault ([#2485](https://github.com/fderuiter/imednet-toolkit/issues/2485)) ([110e3bd](https://github.com/fderuiter/imednet-toolkit/commit/110e3bd2101907cf050caa268c0e17a1e5db8ea8))
* **profiles:** unify CLI and TUI profiles on config.toml with legacy fallback ([#2449](https://github.com/fderuiter/imednet-toolkit/issues/2449)) ([e67e4ba](https://github.com/fderuiter/imednet-toolkit/commit/e67e4ba440dae2db30d150932baff5f61d042d07))
* **tui:** add profile-aware SDK rebind, switcher modal, and shared session state ([#2407](https://github.com/fderuiter/imednet-toolkit/issues/2407)) ([b571623](https://github.com/fderuiter/imednet-toolkit/commit/b5716234a787dd43e1b12652f4a683542bab583c))
* validate SDTM domains and emit stderr export summaries ([#2409](https://github.com/fderuiter/imednet-toolkit/issues/2409)) ([0ee858a](https://github.com/fderuiter/imednet-toolkit/commit/0ee858a2c97ce4c7f2a3035b987cb1d207554137))


### Bug Fixes

* **airflow:** wire connection study_key into ImednetHook._config_from_connection ([#2446](https://github.com/fderuiter/imednet-toolkit/issues/2446)) ([b1f801c](https://github.com/fderuiter/imednet-toolkit/commit/b1f801c2a3eba96b4a6c84063eca95a6319e6e83))
* allow empty study_key collections in resolve_study_key ([#2391](https://github.com/fderuiter/imednet-toolkit/issues/2391)) ([97c1087](https://github.com/fderuiter/imednet-toolkit/commit/97c108733d0cce745a897b24a20bc55fc0509de6))
* **auth:** wire ProfileConfig OIDC verification into load_config with strict isolation ([#2488](https://github.com/fderuiter/imednet-toolkit/issues/2488)) ([0932fa9](https://github.com/fderuiter/imednet-toolkit/commit/0932fa9387e0d0f6a5de7a881fa701ce788969dc))
* **cli:** isolate profile credential resolution and dynamic secret redaction ([#2414](https://github.com/fderuiter/imednet-toolkit/issues/2414)) ([1486c49](https://github.com/fderuiter/imednet-toolkit/commit/1486c49311ad70887189729677ef698586249eff))
* **config:** use scoped dotenv fallback tier below profiles and credential store ([#2491](https://github.com/fderuiter/imednet-toolkit/issues/2491)) ([bad084c](https://github.com/fderuiter/imednet-toolkit/commit/bad084c7a6d5d1fd397c063f552a9a4635f8aec6))
* **core:** improve offline example docs, jsonschema packaging, and CLI export hints ([#2412](https://github.com/fderuiter/imednet-toolkit/issues/2412)) ([ae91156](https://github.com/fderuiter/imednet-toolkit/commit/ae91156dff92792deac9547520378762f8685345))
* **core:** omit removed nodes during Snapshot ODM emission ([#2425](https://github.com/fderuiter/imednet-toolkit/issues/2425)) ([9244736](https://github.com/fderuiter/imednet-toolkit/commit/924473606d29d7c00ef794ab788beac590a05b50))
* **datadict:** support typed CDISC ODM 1.3.2 ItemData elements ([#2444](https://github.com/fderuiter/imednet-toolkit/issues/2444)) ([b99c719](https://github.com/fderuiter/imednet-toolkit/commit/b99c7193c1185e4c95a841922b85c89869cd0964))
* dispose local SQLAlchemy engines in SQL exporters ([#2398](https://github.com/fderuiter/imednet-toolkit/issues/2398)) ([efc1d93](https://github.com/fderuiter/imednet-toolkit/commit/efc1d93c787858fdcc9fc1fb6984b878aa549f04))
* **profiles:** add profile-scoped CredentialStore fallback to resolve_profile_config ([#2487](https://github.com/fderuiter/imednet-toolkit/issues/2487)) ([c707afa](https://github.com/fderuiter/imednet-toolkit/commit/c707afacaae5fc70af0fc9d1fce683d8c8d38ebb))
* resolve ODM file_type from include_deleted and reject Snapshot conflict ([#2395](https://github.com/fderuiter/imednet-toolkit/issues/2395)) ([67012d2](https://github.com/fderuiter/imednet-toolkit/commit/67012d28714934fd7e9acca949544afe73b8e935))
* scope CLI warnings to integrations and unify gate validation ([#2420](https://github.com/fderuiter/imednet-toolkit/issues/2420)) ([86f3527](https://github.com/fderuiter/imednet-toolkit/commit/86f352775e403fd6a362acc4f183513a0339eba9))
* wire async variable refresh and share multi-form export helpers ([#2397](https://github.com/fderuiter/imednet-toolkit/issues/2397)) ([407c1d1](https://github.com/fderuiter/imednet-toolkit/commit/407c1d131c714c84aa05015756d4e333e5ec9186))
* **workflows:** propagate sdk.profile via SPI and shared store path helpers ([#2447](https://github.com/fderuiter/imednet-toolkit/issues/2447)) ([97c0032](https://github.com/fderuiter/imednet-toolkit/commit/97c00325aaf0558b545e2f7f40d069a02b84ba36))


### Performance Improvements

* **core:** unify async export preflight metadata fetches ([#2451](https://github.com/fderuiter/imednet-toolkit/issues/2451)) ([55f0ff9](https://github.com/fderuiter/imednet-toolkit/commit/55f0ff941fae99b990143c198a97f770cbb8d677))
* defer SDTM lineage writes to session flush with incremental tombstones ([#2400](https://github.com/fderuiter/imednet-toolkit/issues/2400)) ([1ee11df](https://github.com/fderuiter/imednet-toolkit/commit/1ee11dfe794ff80957b058ce2f8a2c78715d5ec3))
* expose dirty-subject prior DM key lookup on SdtmLineageSession ([#2401](https://github.com/fderuiter/imednet-toolkit/issues/2401)) ([00aef53](https://github.com/fderuiter/imednet-toolkit/commit/00aef53849d5b7f160ef261e581fff477709be2f))
* **integrations:** gather async tabular prefetch fetches concurrently ([#2445](https://github.com/fderuiter/imednet-toolkit/issues/2445)) ([93623ab](https://github.com/fderuiter/imednet-toolkit/commit/93623ab2f7be7f3f2925a2c1af8d5e2cc3229f2b))
* pre-index queried variables by record ID in build_odm_archive ([#2396](https://github.com/fderuiter/imednet-toolkit/issues/2396)) ([1308107](https://github.com/fderuiter/imednet-toolkit/commit/1308107f34662cda9b44dd5663f3d7420c1fe5f4))

## [2.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v2.0.0...imednet-v2.1.0) (2026-12-14)


### Features

* **export:** add allow_schema_errors parity, readiness score validation, and drop warnings ([#2358](https://github.com/fderuiter/imednet-toolkit/issues/2358)) ([8a2c4f1](https://github.com/fderuiter/imednet-toolkit/commit/8a2c4f18c565fc7f7231d3a4ffe02d974f896c4f))
* **sdtm:** unify label-aware PHI normalization SPI contract ([#2362](https://github.com/fderuiter/imednet-toolkit/issues/2362)) ([e180c35](https://github.com/fderuiter/imednet-toolkit/commit/e180c357bcc3fa67df4b60817dc55026b3bb3fe2))


### Bug Fixes

* **cli:** use effective resolution policy for jobs wait output and JSON errors ([#2355](https://github.com/fderuiter/imednet-toolkit/issues/2355)) ([bbd288a](https://github.com/fderuiter/imednet-toolkit/commit/bbd288abe859f6118a2a424c700e9eca94eb1635))
* default wrapper resolve_results to None and wire policy in pollers ([#2386](https://github.com/fderuiter/imednet-toolkit/issues/2386)) ([e259b02](https://github.com/fderuiter/imednet-toolkit/commit/e259b02de82792a6dafba32cf319f40eba98300c))
* **export:** use canonical facade methods in async tabular exporters ([#2353](https://github.com/fderuiter/imednet-toolkit/issues/2353)) ([83e545c](https://github.com/fderuiter/imednet-toolkit/commit/83e545c1af94ff142dafb009619858db44eeadd1))
* **integrations:** add shared SDK validation decorators at public export entry points ([#2356](https://github.com/fderuiter/imednet-toolkit/issues/2356)) ([7cefbf5](https://github.com/fderuiter/imednet-toolkit/commit/7cefbf55a8229b73af16b3b91c1784cb2c99779f))
* **lint:** re-enable masked Ruff bug and security rules ([#2378](https://github.com/fderuiter/imednet-toolkit/issues/2378)) ([d4fe60a](https://github.com/fderuiter/imednet-toolkit/commit/d4fe60a38de5c46f2314ff994b77cd64e28b31e3))
* **odm:** propagate variable label sensitivity to query annotations and XML pools ([#2382](https://github.com/fderuiter/imednet-toolkit/issues/2382)) ([99e9b4b](https://github.com/fderuiter/imednet-toolkit/commit/99e9b4b117aea12c23dfe812d3f7360792867ab0))
* **phi:** unify label-aware PHI masking through shared SPI helper ([#2381](https://github.com/fderuiter/imednet-toolkit/issues/2381)) ([f8af231](https://github.com/fderuiter/imednet-toolkit/commit/f8af231a61b8317eda6a88ec916efabf1a928344))
* **sinks:** centralize SPI mapper lifecycle and label-aware columnar masking ([#2380](https://github.com/fderuiter/imednet-toolkit/issues/2380)) ([1be3d50](https://github.com/fderuiter/imednet-toolkit/commit/1be3d50a8274564b8f711c84b781123ebde971e1))
* wrap fetch_result and support async study_context in SyncToAsyncFacadeAdapter ([#2387](https://github.com/fderuiter/imednet-toolkit/issues/2387)) ([4b7ca20](https://github.com/fderuiter/imednet-toolkit/commit/4b7ca20a60a88179e3e4de7c99cea78f31abd82d))


### Performance Improvements

* **core:** maintain incremental secondary DM indexes in SdtmLineageSession ([#2364](https://github.com/fderuiter/imednet-toolkit/issues/2364)) ([ea26857](https://github.com/fderuiter/imednet-toolkit/commit/ea268570eaa0844b9530650fac002bb9c507dc60))

## [2.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v1.1.0...imednet-v2.0.0) (2026-12-13)


### BREAKING CHANGES

* **CPython 3.12+ required (`>=3.12,<3.15`):** CPython 3.11 support has been removed across all five distributions and workspace checkouts. Recreate any Python 3.11 or older virtual environments with CPython 3.12, 3.13, or 3.14 before upgrading (for workspace checkouts, run `uv sync --locked --all-packages --all-extras`).
* **`study_context` replaces removed `ctx` parameter:** The deprecated `ctx` constructor parameter has been removed from `GenericEndpoint` and derived base endpoints (passing `ctx` raises `TypeError`). Use `sdk.study_context(study_key)` for scoped study selection (context tokens are restored on exit), and migrate historical three-positional generic constructors to explicit keyword arguments.
* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Features

* add AST stub generator and MockTransport contract suite ([ca21dd9](https://github.com/fderuiter/imednet-toolkit/commit/ca21dd973944c6956ead654fa90105aebf93b067))
* add CLI server filters and bounded fetches ([#1887](https://github.com/fderuiter/imednet-toolkit/issues/1887)) ([4a9f24b](https://github.com/fderuiter/imednet-toolkit/commit/4a9f24b2cdd37059e95ac229da878537506ec9d1))
* add Demographics and Vital Signs profiles and reporting models ([#1746](https://github.com/fderuiter/imednet-toolkit/issues/1746)) ([228becb](https://github.com/fderuiter/imednet-toolkit/commit/228becb8c490bcd58020e98dcff173e39caa5760))
* add label and hierarchy flags to cli export ([#1731](https://github.com/fderuiter/imednet-toolkit/issues/1731)) ([320a21f](https://github.com/fderuiter/imednet-toolkit/commit/320a21f15c33b54ff5b45ac37483710d736021aa))
* add native form DataFrame export ([#1809](https://github.com/fderuiter/imednet-toolkit/issues/1809)) ([b052887](https://github.com/fderuiter/imednet-toolkit/commit/b05288769b8a3f6ce6d9e1d1268bb8f5c7cae822))
* add native to_dataframe methods to visits, intervals, and sites endpoints ([#1823](https://github.com/fderuiter/imednet-toolkit/issues/1823)) ([c979d86](https://github.com/fderuiter/imednet-toolkit/commit/c979d86acfc61dc4b64c254ce00a151e481e8c0f))
* add symmetric CSV upsert and schema-aware CLI dry-run ([#2026](https://github.com/fderuiter/imednet-toolkit/issues/2026)) ([c8bb983](https://github.com/fderuiter/imednet-toolkit/commit/c8bb983c0cee63ecaf5e9f2202c712491a0dd351))
* add tabular record import and CLI write commands ([#1978](https://github.com/fderuiter/imednet-toolkit/issues/1978)) ([358fbb9](https://github.com/fderuiter/imednet-toolkit/commit/358fbb9191035135056cd9513bdeaa281cb4ffe0))
* add troubleshooting guide, clean quick starts, and dual-protocol study_context ([#2285](https://github.com/fderuiter/imednet-toolkit/issues/2285)) ([037932b](https://github.com/fderuiter/imednet-toolkit/commit/037932b3ff96569d6b17a2a064aa07563530eee9))
* **airflow:** add provider metadata, deferrable trigger, and SDK parity ([#2004](https://github.com/fderuiter/imednet-toolkit/issues/2004)) ([2763e22](https://github.com/fderuiter/imednet-toolkit/commit/2763e22cfe08226230345de354731620d22909cf))
* **audit:** add bounded revision filters, chain checks, CLI exports, and DuckDB diffs ([#2145](https://github.com/fderuiter/imednet-toolkit/issues/2145)) ([502dd02](https://github.com/fderuiter/imednet-toolkit/commit/502dd02cce6962620111b45667602fb489b8073f))
* centralize batch coordination and job error diagnostics ([#1909](https://github.com/fderuiter/imednet-toolkit/issues/1909)) ([20232c6](https://github.com/fderuiter/imednet-toolkit/commit/20232c6729f185cf7941cf9585ba1bd9ec089dcb))
* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* **cli:** add horizontal grid scrolling and full detail inspection ([#1884](https://github.com/fderuiter/imednet-toolkit/issues/1884)) ([b51776c](https://github.com/fderuiter/imednet-toolkit/commit/b51776c6b1af465b5096fd5aef0b05b744e71268))
* **cli:** add modal key routing, shortcut overlay, and structured subject-data views ([#2249](https://github.com/fderuiter/imednet-toolkit/issues/2249)) ([6dd2116](https://github.com/fderuiter/imednet-toolkit/commit/6dd2116834e282cd2fdb7786e882a12756c4e7e0))
* **cli:** add modular terminal interface plugin with dynamic discovery ([#1842](https://github.com/fderuiter/imednet-toolkit/issues/1842)) ([e4d5070](https://github.com/fderuiter/imednet-toolkit/commit/e4d50708f828befc900e0d4be35141d2dbd878e7))
* **cli:** add record data filter helper and study_key filter guards ([#1934](https://github.com/fderuiter/imednet-toolkit/issues/1934)) ([dc25fcd](https://github.com/fderuiter/imednet-toolkit/commit/dc25fcd4a57a0c5f2a83f6f7976dd81e13a0d13d))
* **cli:** add users and codings subparsers with filter flags ([#1827](https://github.com/fderuiter/imednet-toolkit/issues/1827)) ([884dd01](https://github.com/fderuiter/imednet-toolkit/commit/884dd018a6161a1eadb7297feb5da5f9fb0fa11a))
* **cli:** add visits subparser and command handlers ([#1815](https://github.com/fderuiter/imednet-toolkit/issues/1815)) ([19f2ed9](https://github.com/fderuiter/imednet-toolkit/commit/19f2ed9182c556b8fea4be3e91db8d16111aed0f))
* **cli:** curate summary tables, acronym headers, and panel paging ([#2031](https://github.com/fderuiter/imednet-toolkit/issues/2031)) ([2940416](https://github.com/fderuiter/imednet-toolkit/commit/294041660d270a3d89a8987a09f80c7488a9af7d))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* **cli:** implement live ANSI terminal progress rendering with poller integration ([#1852](https://github.com/fderuiter/imednet-toolkit/issues/1852)) ([9ea62ef](https://github.com/fderuiter/imednet-toolkit/commit/9ea62ef13339f034e983d8af5b7ba1e1b2048408))
* **cli:** register forms subparser with list command ([#1798](https://github.com/fderuiter/imednet-toolkit/issues/1798)) ([723cb85](https://github.com/fderuiter/imednet-toolkit/commit/723cb85eac7669416ec4209bda1b4e54287f677f))
* **cli:** unify model-aware CLI filtering and scalar coercion ([#1931](https://github.com/fderuiter/imednet-toolkit/issues/1931)) ([fd60c2b](https://github.com/fderuiter/imednet-toolkit/commit/fd60c2bff18bc9f16cce00176663f4063d76c181))
* **cli:** unify PHI masking, grid views, and record pagination via SPI ([#2201](https://github.com/fderuiter/imednet-toolkit/issues/2201)) ([fee7e26](https://github.com/fderuiter/imednet-toolkit/commit/fee7e269b8bd39c8b7e5b7ee88b86dfb3475505e))
* **core:** add DataFrame export to variable endpoints ([#1803](https://github.com/fderuiter/imednet-toolkit/issues/1803)) ([362accb](https://github.com/fderuiter/imednet-toolkit/commit/362accb751868753d88fa6aa7eaec4b7d10bf97e))
* **core:** add query dataframe export matching castor ([#1794](https://github.com/fderuiter/imednet-toolkit/issues/1794)) ([c6514b8](https://github.com/fderuiter/imednet-toolkit/commit/c6514b891658a09251758a89000903afd247065e))
* **core:** bundle postman spec in wheel and resolve via package resources ([#1781](https://github.com/fderuiter/imednet-toolkit/issues/1781)) ([2e920ea](https://github.com/fderuiter/imednet-toolkit/commit/2e920eaf4fadf5010de98fdb3f16eebae8bbfce2))
* **core:** compile endpoint queries with strict schema validation ([#2227](https://github.com/fderuiter/imednet-toolkit/issues/2227)) ([25fa427](https://github.com/fderuiter/imednet-toolkit/commit/25fa42701cddbc3ab90fd52d5223b30a574dfddf))
* **core:** implement built-in simulation transport and in-memory fixture state ([#1735](https://github.com/fderuiter/imednet-toolkit/issues/1735)) ([193ea00](https://github.com/fderuiter/imednet-toolkit/commit/193ea008c01545b3c562e66f3bef6c5f3580d7b5))
* **core:** preserve SDTM attributes in CDISC ODM export ([#1784](https://github.com/fderuiter/imednet-toolkit/issues/1784)) ([f80a7b5](https://github.com/fderuiter/imednet-toolkit/commit/f80a7b5acf340964a1de8fe1bb0b64208b007fe1))
* **core:** unify study_key resolution and support study_context on writes and jobs ([#2345](https://github.com/fderuiter/imednet-toolkit/issues/2345)) ([2a76e81](https://github.com/fderuiter/imednet-toolkit/commit/2a76e813261d9768f9ebd319096df69cf84338f2))
* **core:** validate filter syntax and connector rules client-side ([#1779](https://github.com/fderuiter/imednet-toolkit/issues/1779)) ([880fc4e](https://github.com/fderuiter/imednet-toolkit/commit/880fc4e96cd1d27ce25808344edda7dd63dcb12b))
* curate async autocomplete, enforce deprecation gates, and unify export guides ([#2253](https://github.com/fderuiter/imednet-toolkit/issues/2253)) ([baf5507](https://github.com/fderuiter/imednet-toolkit/commit/baf550788bb649020d99021b50fffcb2290cfbda))
* **datadict:** add model-level OdmArchive merge and validate_odm_archive API ([#2242](https://github.com/fderuiter/imednet-toolkit/issues/2242)) ([4846bde](https://github.com/fderuiter/imednet-toolkit/commit/4846bde826b9c4c3e46b689bce19b2f8c7c99871))
* **datadict:** add unified core loaders for CDISC ODM and REDCap ([#1669](https://github.com/fderuiter/imednet-toolkit/issues/1669)) ([e16658a](https://github.com/fderuiter/imednet-toolkit/commit/e16658a4f9a4b57f93ed1b2fda596464b15ec86e))
* **datadict:** extend DataDictionary and OdmArchive for lossless rule exchange ([#2237](https://github.com/fderuiter/imednet-toolkit/issues/2237)) ([6a0d855](https://github.com/fderuiter/imednet-toolkit/commit/6a0d855700a96ecc9b730375adef86ec99e242fc))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* embed lifecycle invariants in domain models and stores ([#1915](https://github.com/fderuiter/imednet-toolkit/issues/1915)) ([2154ff4](https://github.com/fderuiter/imednet-toolkit/commit/2154ff4479fcee63d70d55407694af3e1d7e3ab9))
* **endpoints:** introduce list-only EDC endpoints with strict validation ([#1856](https://github.com/fderuiter/imednet-toolkit/issues/1856)) ([154dcd1](https://github.com/fderuiter/imednet-toolkit/commit/154dcd18bc142a7445c0f15b654ed5db8c971504))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* **errors,cli:** add structured recovery hints and unify CLI error rendering ([#2347](https://github.com/fderuiter/imednet-toolkit/issues/2347)) ([66e0f73](https://github.com/fderuiter/imednet-toolkit/commit/66e0f7344d984511d004f5ece89bcb986b3bf676))
* expand record request subclasses and resolve batch results ([#2207](https://github.com/fderuiter/imednet-toolkit/issues/2207)) ([c394741](https://github.com/fderuiter/imednet-toolkit/commit/c39474192e3a03f462718d5a91f330953d9ad5ea))
* filter queries by status and add workflow triage CLI ([#2221](https://github.com/fderuiter/imednet-toolkit/issues/2221)) ([e9ac2a0](https://github.com/fderuiter/imednet-toolkit/commit/e9ac2a0f1dca538d789d8b6a16d8129508648867))
* gate study readiness via bounded pre-write spool ([#2229](https://github.com/fderuiter/imednet-toolkit/issues/2229)) ([eb956cd](https://github.com/fderuiter/imednet-toolkit/commit/eb956cd270089577b0cb6407c1fee682a6f1069f))
* integrate typed job polling and CLI JSON contracts ([#1750](https://github.com/fderuiter/imednet-toolkit/issues/1750)) ([72e8957](https://github.com/fderuiter/imednet-toolkit/commit/72e8957959159467c22875757526ac0d232e5a38))
* **integrations:** implement native async tabular exporters on async streaming core ([#2337](https://github.com/fderuiter/imednet-toolkit/issues/2337)) ([6288faa](https://github.com/fderuiter/imednet-toolkit/commit/6288faa876455613362b6567fe652a35576ae832))
* interactive keyboard data grid with side panel inspection ([#1841](https://github.com/fderuiter/imednet-toolkit/issues/1841)) ([ec7aa0a](https://github.com/fderuiter/imednet-toolkit/commit/ec7aa0abe52b10f5d02ca79bcb5f92dc968082a2))
* introduce unified batch outcome model and verification policy ([#2348](https://github.com/fderuiter/imednet-toolkit/issues/2348)) ([021e5af](https://github.com/fderuiter/imednet-toolkit/commit/021e5afb91bd0e0f1e0315345c78a304d2513557))
* **jobs:** implement pydantic job lifecycle state machine with monotonic transition validation ([#1674](https://github.com/fderuiter/imednet-toolkit/issues/1674)) ([a8f171e](https://github.com/fderuiter/imednet-toolkit/commit/a8f171eeb48df2108c2ad3b26716f9b4792fa047))
* **models:** generate overloaded constructor stubs for aliased models ([#2011](https://github.com/fderuiter/imednet-toolkit/issues/2011)) ([5d71610](https://github.com/fderuiter/imednet-toolkit/commit/5d7161080e0d56267b702ed88bbb6225bbabafa8))
* native CDISC ODM XML serialization and SDTM domain mapper ([#1745](https://github.com/fderuiter/imednet-toolkit/issues/1745)) ([426723d](https://github.com/fderuiter/imednet-toolkit/commit/426723d8bb1b5c95843fb81960ad3ccdafc95147))
* **onboarding:** harden quickstarts, Bash wizard, and CLI defaults ([#2247](https://github.com/fderuiter/imednet-toolkit/issues/2247)) ([241bf44](https://github.com/fderuiter/imednet-toolkit/commit/241bf446d073afd38b9afe8986d333eb1b26246b))
* override get in studies operation definition ([#1854](https://github.com/fderuiter/imednet-toolkit/issues/1854)) ([dbfd03a](https://github.com/fderuiter/imednet-toolkit/commit/dbfd03aff8897ba7881cf5786bc506f21ae75170))
* query lifecycle state machine with formal discrepancy status enum ([#1673](https://github.com/fderuiter/imednet-toolkit/issues/1673)) ([9176fe3](https://github.com/fderuiter/imednet-toolkit/commit/9176fe363ba7d3425f9d6996e69b6896e0faf7ef))
* **records:** add to_dataframe export to records endpoints ([#1658](https://github.com/fderuiter/imednet-toolkit/issues/1658)) ([8390b1e](https://github.com/fderuiter/imednet-toolkit/commit/8390b1edc88e77dda3ea6e9ec8a8f2b200a938ce))
* **records:** normalize and expand BaseRecordRequest models across record writes ([#2200](https://github.com/fderuiter/imednet-toolkit/issues/2200)) ([1fd6f3c](https://github.com/fderuiter/imednet-toolkit/commit/1fd6f3c220aab007f71ba6d4b7c073f530af2e23))
* run stub-free mypy on models and enforce local stub checks ([#2213](https://github.com/fderuiter/imednet-toolkit/issues/2213)) ([846a89a](https://github.com/fderuiter/imednet-toolkit/commit/846a89a089153e49230a1ed113e822d267d46df0))
* **security:** unify terminal PHI masking and secure CLI sink secret inputs ([#2255](https://github.com/fderuiter/imednet-toolkit/issues/2255)) ([740d23e](https://github.com/fderuiter/imednet-toolkit/commit/740d23e5b030a4aab8806842022fe5b4e378c39c))
* **simulation:** add contract routes, filter operators, and pagination envelopes ([#1905](https://github.com/fderuiter/imednet-toolkit/issues/1905)) ([66e8f7a](https://github.com/fderuiter/imednet-toolkit/commit/66e8f7a7d3bd605d0f1b1b6524e0b65c94b28755))
* **sinks:** add shared AsyncExportSink offload hooks and MongoDB fixes ([#2340](https://github.com/fderuiter/imednet-toolkit/issues/2340)) ([8f4e3ca](https://github.com/fderuiter/imednet-toolkit/commit/8f4e3cada1c7896eafb764f37aba0b782c0943fa))
* **spi:** introduce formal SPI sink_base and dynamic entry point discovery ([#1773](https://github.com/fderuiter/imednet-toolkit/issues/1773)) ([f5817de](https://github.com/fderuiter/imednet-toolkit/commit/f5817de89f43a6f0916cfb8604e1f55c7c2afca7))
* **standards:** implement CDASH and SDTM deterministic normalization engine ([#1744](https://github.com/fderuiter/imednet-toolkit/issues/1744)) ([c1ba240](https://github.com/fderuiter/imednet-toolkit/commit/c1ba240565c08f7fb04563fc95b896e729990018))
* **subjects:** add to_dataframe export to subjects endpoints ([#1728](https://github.com/fderuiter/imednet-toolkit/issues/1728)) ([3804979](https://github.com/fderuiter/imednet-toolkit/commit/38049795dfeabf185f9c92bee5d67a9343b44faf))
* **tui:** add inline job detail pane and default PHI masking ([#2034](https://github.com/fderuiter/imednet-toolkit/issues/2034)) ([059cc10](https://github.com/fderuiter/imednet-toolkit/commit/059cc1022a32717558d79cff9b8b7bf1ae2ba694))
* unify async-first core engine and native async database sinks ([#2190](https://github.com/fderuiter/imednet-toolkit/issues/2190)) ([906c493](https://github.com/fderuiter/imednet-toolkit/commit/906c493a9f840a21690f5b6149541e675b8a4bf0))
* unify CDISC ODM 1.3.2 and Dataset-JSON v1.1 exchange ([#2188](https://github.com/fderuiter/imednet-toolkit/issues/2188)) ([06fc815](https://github.com/fderuiter/imednet-toolkit/commit/06fc815163d5f5c8e56c439297b3d4ad437903ef))
* unify DataDictionary validation with XML rule evaluator ([#1913](https://github.com/fderuiter/imednet-toolkit/issues/1913)) ([2595f8e](https://github.com/fderuiter/imednet-toolkit/commit/2595f8e43ccf70f03dbe94ae3200143cdbfefb19))
* unify Record normalization and DataFrame masking pipelines ([#2203](https://github.com/fderuiter/imednet-toolkit/issues/2203)) ([c93a3c9](https://github.com/fderuiter/imednet-toolkit/commit/c93a3c9d8703755e73cca2d066a679f8889f35ea))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))
* **users:** add native DataFrame export for user endpoints ([#1860](https://github.com/fderuiter/imednet-toolkit/issues/1860)) ([53e375e](https://github.com/fderuiter/imednet-toolkit/commit/53e375eb0ca7be693deca45aae1830cb75d46b6d))
* validate deterministic status transitions in TriageStore ([#1655](https://github.com/fderuiter/imednet-toolkit/issues/1655)) ([3afdb60](https://github.com/fderuiter/imednet-toolkit/commit/3afdb60a3f13d34d793cd6b3f1661c99dca5245b))
* **validation:** enforce structured hard-error blocking in quality gate ([#2332](https://github.com/fderuiter/imednet-toolkit/issues/2332)) ([2bd069e](https://github.com/fderuiter/imednet-toolkit/commit/2bd069eb6cbb499302406e2d8aa95ffbad6c9692))
* **validation:** propagate capability warnings and empirical readiness scores ([#2252](https://github.com/fderuiter/imednet-toolkit/issues/2252)) ([cea7fdc](https://github.com/fderuiter/imednet-toolkit/commit/cea7fdcc0605202482ef9d52cbfc319bcd9090e1))
* **workflows:** bridge QueryManagementWorkflow to TriageStore with schema v2 ([#1977](https://github.com/fderuiter/imednet-toolkit/issues/1977)) ([62e5694](https://github.com/fderuiter/imednet-toolkit/commit/62e56947ab9a78b04d0c4381479a957543b9de88))
* **workflows:** persist query context in triage store and isolate simulation stores ([#2248](https://github.com/fderuiter/imednet-toolkit/issues/2248)) ([b7b222c](https://github.com/fderuiter/imednet-toolkit/commit/b7b222c174492dc8e49b3d74927078cfffa7a183))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))


### Bug Fixes

* **airflow:** enforce optimistic Variable CAS and target-scoped stream names ([#2152](https://github.com/fderuiter/imednet-toolkit/issues/2152)) ([fd55407](https://github.com/fderuiter/imednet-toolkit/commit/fd55407d6543aa4a2d4dbb1d5838b24d77c43a88))
* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* **airflow:** use Airflow Variable checkpoints and verify Job resultUrl ([#1995](https://github.com/fderuiter/imednet-toolkit/issues/1995)) ([ce2e65c](https://github.com/fderuiter/imednet-toolkit/commit/ce2e65c14ce46ad999d80498d4f78d9d0fcbc7d2))
* align Dataset-JSON v1.1, ODM 1.3.2 snapshots, and workflow PHI masking ([#2204](https://github.com/fderuiter/imednet-toolkit/issues/2204)) ([1964276](https://github.com/fderuiter/imednet-toolkit/commit/19642769bee036a4ec42f3b02a028a26bca554f7))
* align DD deprecation via shared SPI classifier ([#2294](https://github.com/fderuiter/imednet-toolkit/issues/2294)) ([f74b1e6](https://github.com/fderuiter/imednet-toolkit/commit/f74b1e67b0fcd6f296327dcecae55abe12fa29e1))
* align export contracts across SDK, CLI, and Airflow ([#2150](https://github.com/fderuiter/imednet-toolkit/issues/2150)) ([05702c6](https://github.com/fderuiter/imednet-toolkit/commit/05702c63d18abc56879be6a821e4796760ddebc2))
* align filters, exports, and DuckDB revision schemas ([478f0fb](https://github.com/fderuiter/imednet-toolkit/commit/478f0fb44d34ffba811cfe816bc2865848106582))
* align package manifests, contributor docs, and drift validators ([#2038](https://github.com/fderuiter/imednet-toolkit/issues/2038)) ([d0fa6a5](https://github.com/fderuiter/imednet-toolkit/commit/d0fa6a51660645035f8f77607302c63ee8d30cd5))
* align sink showcases and enforce symbol-level showcase validation ([#1920](https://github.com/fderuiter/imednet-toolkit/issues/1920)) ([0536005](https://github.com/fderuiter/imednet-toolkit/commit/053600566fd550f3379edd35a3ce4d04125e2994))
* **auth:** enforce cryptographic signature and claims verification in OIDCAuth ([#1801](https://github.com/fderuiter/imednet-toolkit/issues/1801)) ([87f2881](https://github.com/fderuiter/imednet-toolkit/commit/87f28811e15e634b612f849403d91d5c02bfa255))
* bound fuzzing runtime, retain crash artifacts, and enforce job timeouts ([#2212](https://github.com/fderuiter/imednet-toolkit/issues/2212)) ([c1c0058](https://github.com/fderuiter/imednet-toolkit/commit/c1c005812c3a2eaeefc1b6b1a335be2a2408786e))
* bridge deprecated workflow shims and registry async markers ([#2235](https://github.com/fderuiter/imednet-toolkit/issues/2235)) ([7e38519](https://github.com/fderuiter/imednet-toolkit/commit/7e385199ea448e1ac01531370792ee4d52e0f54f))
* **cdisc:** centralize whitelist scoping in build_odm_archive ([#2334](https://github.com/fderuiter/imednet-toolkit/issues/2334)) ([ca1700c](https://github.com/fderuiter/imednet-toolkit/commit/ca1700c72ea533829ee1caf7169cf3f8e42f6437))
* **cdisc:** enforce Dataset-JSON single-file guards, type coercion, and v1.1 validation ([#2226](https://github.com/fderuiter/imednet-toolkit/issues/2226)) ([ccbd2a0](https://github.com/fderuiter/imednet-toolkit/commit/ccbd2a030050242ca5b773aa40e76ab3bc81cce5))
* **cdisc:** pass Transactional file type for deleted ODM exports ([#2341](https://github.com/fderuiter/imednet-toolkit/issues/2341)) ([7e6a2b3](https://github.com/fderuiter/imednet-toolkit/commit/7e6a2b3dc787931fcbde108a6c977c916c8b9065))
* **cdisc:** share identifier PHI resolver across ODM and Dataset-JSON exports ([#2301](https://github.com/fderuiter/imednet-toolkit/issues/2301)) ([afb6670](https://github.com/fderuiter/imednet-toolkit/commit/afb6670479cdb436efdf07be9ae6f0ee928e605b))
* **ci:** include deleted and renamed paths in CI impact planning ([#2260](https://github.com/fderuiter/imednet-toolkit/issues/2260)) ([6220227](https://github.com/fderuiter/imednet-toolkit/commit/622022767edf2c6f7932c0bfa817bc42303c3082))
* **cli,sdk:** unify SDK/CLI diagnostics and resilient wizard prompts ([#2250](https://github.com/fderuiter/imednet-toolkit/issues/2250)) ([7725fab](https://github.com/fderuiter/imednet-toolkit/commit/7725fab04b606a96fb78ae29229246e9aa0dfbd4))
* **cli,tui:** unify TTY policy, contrast badges, and TUI layout ([#1994](https://github.com/fderuiter/imednet-toolkit/issues/1994)) ([a1afe02](https://github.com/fderuiter/imednet-toolkit/commit/a1afe024e6441143c33dae3ba1bee7a6c2d28a09))
* **cli:** add version flags, module entry points, leaf global flags, and clean metavars ([#2278](https://github.com/fderuiter/imednet-toolkit/issues/2278)) ([c839ee2](https://github.com/fderuiter/imednet-toolkit/commit/c839ee2657d095c7e14d5bf2b7bc3a45aea4eafa))
* **cli:** defer dotenv loading with environment guards ([#1727](https://github.com/fderuiter/imednet-toolkit/issues/1727)) ([1f71b1c](https://github.com/fderuiter/imednet-toolkit/commit/1f71b1c76c6d3ced8451143b53c423e2ce15c89b))
* **cli:** enhance central CLI dispatcher for active subparser help ([#1667](https://github.com/fderuiter/imednet-toolkit/issues/1667)) ([4bedd72](https://github.com/fderuiter/imednet-toolkit/commit/4bedd722609c1f5fbc8df5bc5966e74b5cdef0d0))
* **cli:** mask PHI in records list JSON and interactive views ([#2153](https://github.com/fderuiter/imednet-toolkit/issues/2153)) ([0173137](https://github.com/fderuiter/imednet-toolkit/commit/0173137337053a0969f4550af16b056e5fe61438))
* **cli:** redirect CLI errors to standard error stream ([#1701](https://github.com/fderuiter/imednet-toolkit/issues/1701)) ([b51b8c1](https://github.com/fderuiter/imednet-toolkit/commit/b51b8c199b8b2c06f68be0e41dfac75630a8d634))
* **cli:** refine grid truncation recovery and panel controls ([#1963](https://github.com/fderuiter/imednet-toolkit/issues/1963)) ([0546b25](https://github.com/fderuiter/imednet-toolkit/commit/0546b2514a406d41bda64519a0d531ca0a9256f8))
* **cli:** silently load dotenv lazily in SDK context ([#1729](https://github.com/fderuiter/imednet-toolkit/issues/1729)) ([5ce027a](https://github.com/fderuiter/imednet-toolkit/commit/5ce027a73ae209795ee283f6233e40c0afb1fd16))
* **cli:** support narrow modal load-all, help scrolling, and search bar left-scroll ([#2273](https://github.com/fderuiter/imednet-toolkit/issues/2273)) ([3353eb9](https://github.com/fderuiter/imednet-toolkit/commit/3353eb95cd40010e5d63628a9f47b3467c2cc240))
* **cli:** support Unicode display widths, UTF-8 search, and control-char sanitization ([#1939](https://github.com/fderuiter/imednet-toolkit/issues/1939)) ([0c80439](https://github.com/fderuiter/imednet-toolkit/commit/0c8043900d124991513987fe9833a4d0b98c9813))
* **cli:** thread endpoint filter allowlists through CLI preflight ([bee7d00](https://github.com/fderuiter/imednet-toolkit/commit/bee7d00fcc205c4acfdcdd256a3d0eb2a391d859))
* **cli:** unify CLI contracts in core SPI ([#1960](https://github.com/fderuiter/imednet-toolkit/issues/1960)) ([7f0c9fa](https://github.com/fderuiter/imednet-toolkit/commit/7f0c9fa742facb4c72c5beeae2ef9adc90434d82))
* **cli:** unify CLI output and format contracts via SPI ([#1987](https://github.com/fderuiter/imednet-toolkit/issues/1987)) ([2caa9c6](https://github.com/fderuiter/imednet-toolkit/commit/2caa9c6c14a61b73739bba133fdb222e1b217b97))
* **cli:** unify record-data filters, flag aliases, and help sorting ([#2346](https://github.com/fderuiter/imednet-toolkit/issues/2346)) ([fe43088](https://github.com/fderuiter/imednet-toolkit/commit/fe4308866a5ce14261cb6e3664183e44466b4760))
* **cli:** unify terminal policy with opt-out interactive mode ([#1888](https://github.com/fderuiter/imednet-toolkit/issues/1888)) ([066801e](https://github.com/fderuiter/imednet-toolkit/commit/066801e349af5b96b543b7e261aad7b06c9d879e))
* **cli:** unify write pipeline with attached batch summaries ([#2052](https://github.com/fderuiter/imednet-toolkit/issues/2052)) ([e150aa5](https://github.com/fderuiter/imednet-toolkit/commit/e150aa574efc1d3ee702504299246d3d1f90b737))
* **contracts:** purify Postman contracts and enforce upstream schemas ([#2074](https://github.com/fderuiter/imednet-toolkit/issues/2074)) ([51fa1aa](https://github.com/fderuiter/imednet-toolkit/commit/51fa1aa8a0d137528a0695a28fbe2dd5ac030e62))
* **core,airflow:** guard optional pandas import and stabilize Airflow 3.4 CI suites ([#2005](https://github.com/fderuiter/imednet-toolkit/issues/2005)) ([b0e99ff](https://github.com/fderuiter/imednet-toolkit/commit/b0e99ff852d5e19c3d88b5d312a0a4cb39da344f))
* **core:** add fail-fast pandas preflight to endpoint DataFrame exports ([#1866](https://github.com/fderuiter/imednet-toolkit/issues/1866)) ([6fb8f0e](https://github.com/fderuiter/imednet-toolkit/commit/6fb8f0e34fc37fa1516a59eb1afe6c61a6d81ec8))
* **core:** align batch convenience dry-runs, CLI JSON errors, and job polling ([#2127](https://github.com/fderuiter/imednet-toolkit/issues/2127)) ([a0356bf](https://github.com/fderuiter/imednet-toolkit/commit/a0356bfc523cd69ed8b1a2885c72adb77f8fed13))
* **core:** align dynamic stubs and endpoint contracts ([#1967](https://github.com/fderuiter/imednet-toolkit/issues/1967)) ([429b69c](https://github.com/fderuiter/imednet-toolkit/commit/429b69c68b23896e18962b83cea88c9d649aa56a))
* **core:** align predicates, status strings, and cached queries ([#2172](https://github.com/fderuiter/imednet-toolkit/issues/2172)) ([5230618](https://github.com/fderuiter/imednet-toolkit/commit/523061838aa8e9019e5b596da75a95939f943bcd))
* **core:** centralize operator-aware UTC date bound expansion ([#2327](https://github.com/fderuiter/imednet-toolkit/issues/2327)) ([26d13b3](https://github.com/fderuiter/imednet-toolkit/commit/26d13b362c607337959d7e6827a39d25037c9fc2))
* **core:** enforce declarative endpoint query and sort contracts ([#2240](https://github.com/fderuiter/imednet-toolkit/issues/2240)) ([e1ed6e8](https://github.com/fderuiter/imednet-toolkit/commit/e1ed6e82aeb577d12b2d5644b391eb2ac12d9aba))
* **core:** evolve export sinks and schema caches in place ([#2162](https://github.com/fderuiter/imednet-toolkit/issues/2162)) ([fb75979](https://github.com/fderuiter/imednet-toolkit/commit/fb75979e4951dd9f7dd4de1399a23150f5c476be))
* **core:** harden HTTP transport with compatible error bridge ([#2154](https://github.com/fderuiter/imednet-toolkit/issues/2154)) ([eff747a](https://github.com/fderuiter/imednet-toolkit/commit/eff747a07f619cdceecd17bc79c7b38c37981ea4))
* **core:** harden validation, logic evaluation, and ODM 1.3 round-trips ([#2069](https://github.com/fderuiter/imednet-toolkit/issues/2069)) ([09a8846](https://github.com/fderuiter/imednet-toolkit/commit/09a88460ec9a06f76ae7ae7cd3be4ec3f4a5254a))
* **core:** preserve CDISC ODM SDTM attributes in data dictionary ([#1743](https://github.com/fderuiter/imednet-toolkit/issues/1743)) ([33327cc](https://github.com/fderuiter/imednet-toolkit/commit/33327cceb681eb76ce553687295a0171f40b9995))
* **core:** preserve DefaultRetryPolicy for SDK retry arguments ([#1917](https://github.com/fderuiter/imednet-toolkit/issues/1917)) ([ef8733e](https://github.com/fderuiter/imednet-toolkit/commit/ef8733e5429f5ec3e6d4bc232a564f6b02d88a7c))
* **core:** restrict evaluator method calls to safe allowlist ([#1806](https://github.com/fderuiter/imednet-toolkit/issues/1806)) ([980cb31](https://github.com/fderuiter/imednet-toolkit/commit/980cb315882a9c5df17429beb09e8524f3e339fd))
* **core:** scope attempt probe leases, origin breakers, and iterator cursors ([#2195](https://github.com/fderuiter/imednet-toolkit/issues/2195)) ([5d095bd](https://github.com/fderuiter/imednet-toolkit/commit/5d095bd20739260680dfc2033ab2e62e4dfb60e5))
* **core:** scope circuit breakers with probe leases ([#1965](https://github.com/fderuiter/imednet-toolkit/issues/1965)) ([025dd10](https://github.com/fderuiter/imednet-toolkit/commit/025dd10fb4c602339cee317cb0a5444e073088e1))
* **core:** short-circuit empty-list filters to return zero results ([#2338](https://github.com/fderuiter/imednet-toolkit/issues/2338)) ([563390c](https://github.com/fderuiter/imednet-toolkit/commit/563390c68366068db1d09ab0b1c7a86c6000c678))
* **core:** synchronize workflow plugin contract and documentation ([#1799](https://github.com/fderuiter/imednet-toolkit/issues/1799)) ([29e1366](https://github.com/fderuiter/imednet-toolkit/commit/29e13668c2f5dc4e216ade51f6ffa4fd413f83e9))
* **core:** validate sink keyword arguments strictly in export dispatcher ([#2290](https://github.com/fderuiter/imednet-toolkit/issues/2290)) ([a344cab](https://github.com/fderuiter/imednet-toolkit/commit/a344cab8cd8a51aa9a9d8b96d07776d2517c45aa))
* **datadict:** collect all validate warnings and fail loudly on missing REDCap headers ([#2276](https://github.com/fderuiter/imednet-toolkit/issues/2276)) ([d7cf566](https://github.com/fderuiter/imednet-toolkit/commit/d7cf566dc4744b3c77bb89bcf223fab9424b422b))
* **datadict:** discriminate file targets in CDISC ODM and REDCap loaders ([#1800](https://github.com/fderuiter/imednet-toolkit/issues/1800)) ([db05ec7](https://github.com/fderuiter/imednet-toolkit/commit/db05ec771050779759eb980f68280f9fc0f5a278))
* **datadict:** discriminate file targets in schema validation ([#1723](https://github.com/fderuiter/imednet-toolkit/issues/1723)) ([51a7dfe](https://github.com/fderuiter/imednet-toolkit/commit/51a7dfedc95b63bd10d081870eb72ff2e0f422af))
* **datadict:** fix REDCap loader, rule diffs, zero-valued models, and CLI formats ([#2192](https://github.com/fderuiter/imednet-toolkit/issues/2192)) ([7612c42](https://github.com/fderuiter/imednet-toolkit/commit/7612c429723a5f67a58e16dabdee766a2723bd8f))
* **datadict:** guard LogicTreeEvaluator regex rules against ReDoS ([#2055](https://github.com/fderuiter/imednet-toolkit/issues/2055)) ([69ca40c](https://github.com/fderuiter/imednet-toolkit/commit/69ca40c62fc0c417d4bafa71b491b55ff14db6e4))
* **datadict:** normalize loaders and preserve ODM v1.0 fidelity ([#1906](https://github.com/fderuiter/imednet-toolkit/issues/1906)) ([265473e](https://github.com/fderuiter/imednet-toolkit/commit/265473e52ec644002359386f99a99c25ba71d846))
* **datadict:** prefer delta metadata in ODM archive merges ([#2296](https://github.com/fderuiter/imednet-toolkit/issues/2296)) ([ee270d5](https://github.com/fderuiter/imednet-toolkit/commit/ee270d56cf06c91df924f73e00d40ce4dab8f688))
* **datadict:** propagate DMY date order through Dataset-JSON cell coercion ([#2298](https://github.com/fderuiter/imednet-toolkit/issues/2298)) ([6721f2f](https://github.com/fderuiter/imednet-toolkit/commit/6721f2f96735b4430e431aa4f309ec79642e1f56))
* **datadict:** scope ODM XML ID resolution and PHI annotation tracking per container ([#2314](https://github.com/fderuiter/imednet-toolkit/issues/2314)) ([4babda2](https://github.com/fderuiter/imednet-toolkit/commit/4babda2a097ce889687e9b72b981bf5ed22b81b8))
* **datadict:** share matching ODM definitions and qualify divergences ([#1921](https://github.com/fderuiter/imednet-toolkit/issues/1921)) ([62c147b](https://github.com/fderuiter/imednet-toolkit/commit/62c147beb0a1503b336b378f52a3eb4236bb751c))
* **docs:** add semantic control border token for interactive controls ([#2286](https://github.com/fderuiter/imednet-toolkit/issues/2286)) ([582109a](https://github.com/fderuiter/imednet-toolkit/commit/582109a2f45b1e332d5176d08b0d76bf43389ec4))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* **docs:** preserve runtime metadata and scope canonical autodoc ([#1933](https://github.com/fderuiter/imednet-toolkit/issues/1933)) ([e68fa9b](https://github.com/fderuiter/imednet-toolkit/commit/e68fa9b896e99049c16533a1f4549393e3cb4ff0))
* enforce canonical request, error, and contract boundaries ([#2225](https://github.com/fderuiter/imednet-toolkit/issues/2225)) ([962f871](https://github.com/fderuiter/imednet-toolkit/commit/962f871d2f13536adcdb37f053b0e48cd7c00ce0))
* enforce endpoint filter registries and list-only contracts ([#1893](https://github.com/fderuiter/imednet-toolkit/issues/1893)) ([ed927c0](https://github.com/fderuiter/imednet-toolkit/commit/ed927c0f67f9983cc1ba38fb0b0b5df95358ea87))
* enforce explicit triage paths, contextual validators, and shared QueryStatus ([#2234](https://github.com/fderuiter/imednet-toolkit/issues/2234)) ([c30de4c](https://github.com/fderuiter/imednet-toolkit/commit/c30de4cefcf3f5c966d8c25e0798e615fb02b3ef))
* enforce ODM 1.3.2 XSD gates and spooled stream metadata ([#2222](https://github.com/fderuiter/imednet-toolkit/issues/2222)) ([1777da0](https://github.com/fderuiter/imednet-toolkit/commit/1777da056c45b8ef4c95f6afe61775e9afd79843))
* enforce strict schemas and expand standards profiles ([#2115](https://github.com/fderuiter/imednet-toolkit/issues/2115)) ([cacdb06](https://github.com/fderuiter/imednet-toolkit/commit/cacdb0686b3e9db4f376c819b204f96b5cf4c1dd))
* **errors:** propagate diagnostic context and token-aware redaction ([#2012](https://github.com/fderuiter/imednet-toolkit/issues/2012)) ([0fe406c](https://github.com/fderuiter/imednet-toolkit/commit/0fe406c30e1efcba717e4bc05a7a36701db45ea4))
* evaluate pagination and limit slices after client-side filters ([#2232](https://github.com/fderuiter/imednet-toolkit/issues/2232)) ([e3e9627](https://github.com/fderuiter/imednet-toolkit/commit/e3e96275897ed9f930b5d5839447974fb096b046))
* **export:** create missing export directories and surface path errors ([#2289](https://github.com/fderuiter/imednet-toolkit/issues/2289)) ([12f1e1b](https://github.com/fderuiter/imednet-toolkit/commit/12f1e1b13397940c996f16d7f5b9fc6c58579e01))
* **export:** enforce idempotent incremental syncs and retain SDTM lineage ([#2068](https://github.com/fderuiter/imednet-toolkit/issues/2068)) ([29f9857](https://github.com/fderuiter/imednet-toolkit/commit/29f9857e2b5ad022a6a3c3bd6dc2ab860a0635a8))
* **export:** reconcile incremental exports directly in destination files ([#1964](https://github.com/fderuiter/imednet-toolkit/issues/1964)) ([f8a7758](https://github.com/fderuiter/imednet-toolkit/commit/f8a775886c2c94910ac9853afc0f1266b318ac18))
* **export:** validate SQL identifiers, directory paths, and study keys in DuckDB queries ([#1657](https://github.com/fderuiter/imednet-toolkit/issues/1657)) ([39eaa07](https://github.com/fderuiter/imednet-toolkit/commit/39eaa076b4a09e41f862f4c1b670c47c9e6888fa))
* hydrate schema caches from forms and align contracts ([#2223](https://github.com/fderuiter/imednet-toolkit/issues/2223)) ([54dcda4](https://github.com/fderuiter/imednet-toolkit/commit/54dcda482beddab1de3ae0bddc7a711c03e65eeb))
* **integrations:** cap quality-gate watermarks and harden incremental syncs ([#2003](https://github.com/fderuiter/imednet-toolkit/issues/2003)) ([7c8d933](https://github.com/fderuiter/imednet-toolkit/commit/7c8d9339b6c9c04d50b975cfa9f3a16d7226ac2b))
* **integrations:** resolve persisted watermarks in async tabular prefetch ([#2323](https://github.com/fderuiter/imednet-toolkit/issues/2323)) ([a284e1a](https://github.com/fderuiter/imednet-toolkit/commit/a284e1a65ab2fe4d1258d64d4f0069bb0af4aa61))
* isolate test paths and default DuckDB fixtures to in-memory mode ([#1739](https://github.com/fderuiter/imednet-toolkit/issues/1739)) ([e320d06](https://github.com/fderuiter/imednet-toolkit/commit/e320d06e9fc0684f8d4ca7e9c8c9e9611be55b69))
* **models:** enforce context-aware strict normalizers and unified model stubs ([#2062](https://github.com/fderuiter/imednet-toolkit/issues/2062)) ([dfd2aad](https://github.com/fderuiter/imednet-toolkit/commit/dfd2aad03ffde57a0d9e6372800691df8cf57b61))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* **models:** separate wire aliases and align static model overrides ([#2193](https://github.com/fderuiter/imednet-toolkit/issues/2193)) ([f4d7db8](https://github.com/fderuiter/imednet-toolkit/commit/f4d7db8d20261d16803ba4c19b5bf19b209d1f76))
* normalize object-column temporal values for SQLite exports ([#2137](https://github.com/fderuiter/imednet-toolkit/issues/2137)) ([8b430aa](https://github.com/fderuiter/imednet-toolkit/commit/8b430aa09d163603648b090e885102e35309e568))
* normalize pagination bounds and filters in endpoint strategies ([#1918](https://github.com/fderuiter/imednet-toolkit/issues/1918)) ([add6048](https://github.com/fderuiter/imednet-toolkit/commit/add6048a46fb53011dc1b97c23328d961765d851))
* normalize UTC bounds and filter multi-item workflow sets locally ([#2182](https://github.com/fderuiter/imednet-toolkit/issues/2182)) ([20ee236](https://github.com/fderuiter/imednet-toolkit/commit/20ee23600dcd4e4ac5f89f1c41e2472d970d96bd))
* parse nested metadata.error envelopes and dispatch upstream error codes ([#1885](https://github.com/fderuiter/imednet-toolkit/issues/1885)) ([a9aca28](https://github.com/fderuiter/imednet-toolkit/commit/a9aca280555b534b61c58ac2424de649cd0d38bd))
* pass resolved Config and scope HTTP client lifecycles ([#1929](https://github.com/fderuiter/imednet-toolkit/issues/1929)) ([ff6775b](https://github.com/fderuiter/imednet-toolkit/commit/ff6775b444dac188d128533afa0e5cdc87c48f14))
* preserve uncommitted watermarks, recover stale leases, and chain sanitized batch causes ([#1955](https://github.com/fderuiter/imednet-toolkit/issues/1955)) ([cc69622](https://github.com/fderuiter/imednet-toolkit/commit/cc696223e5e0e3e4196f4c76f7ee0ce8f967c523))
* **records:** enforce targeting validators on request models and dispatch ([#2244](https://github.com/fderuiter/imednet-toolkit/issues/2244)) ([2f1c535](https://github.com/fderuiter/imednet-toolkit/commit/2f1c53501bb53c1c1679f5ad50e76981ef633eed))
* repair core and Airflow runtime contracts ([#2176](https://github.com/fderuiter/imednet-toolkit/issues/2176)) ([df53a15](https://github.com/fderuiter/imednet-toolkit/commit/df53a15205b5bf73aef35d8a04987b9448453325))
* resolve Airflow destination connections and merge Snowflake batches ([c2a1b79](https://github.com/fderuiter/imednet-toolkit/commit/c2a1b7955b86c5c58e9339a80ffd90f3ddf94c07))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))
* scope HTTP auth, isolate circuit breakers, and make job pollers cooperative ([#1947](https://github.com/fderuiter/imednet-toolkit/issues/1947)) ([e15e872](https://github.com/fderuiter/imednet-toolkit/commit/e15e8724825bae66d8a03bc0f2522e3bf1e9ffde))
* **sdk:** centralize injected client adoption in _BaseSDK ([#2292](https://github.com/fderuiter/imednet-toolkit/issues/2292)) ([0bc1582](https://github.com/fderuiter/imednet-toolkit/commit/0bc15826433e7e85b6e6cca5dbd26ec16051c87a))
* **sdtm:** coalesce DM in SdtmLineageSession and enforce SDTM v1.7 guards ([#2228](https://github.com/fderuiter/imednet-toolkit/issues/2228)) ([7247ccd](https://github.com/fderuiter/imednet-toolkit/commit/7247ccd90a52f9e9edf1c644a4673ba35adf174d))
* **sdtm:** domain-scoped lineage sessions, target watermarks, and sibling-aware DM voids ([#2239](https://github.com/fderuiter/imednet-toolkit/issues/2239)) ([01d9d52](https://github.com/fderuiter/imednet-toolkit/commit/01d9d52cb8550625e8672ff57acf2ac661a6b58d))
* **sdtm:** propagate form-scoped variable labels through normalizer and builder ([#2330](https://github.com/fderuiter/imednet-toolkit/issues/2330)) ([4372b9a](https://github.com/fderuiter/imednet-toolkit/commit/4372b9a00517320e6eedcb6ba79a49b0bfa3d88f))
* **sdtm:** unify core SPI domain routing, chronological sequencing, and readiness gates ([#2135](https://github.com/fderuiter/imednet-toolkit/issues/2135)) ([032feaa](https://github.com/fderuiter/imednet-toolkit/commit/032feaa24e0cbb89db038b6bdbd94b62af5ec16f))
* **sdtm:** unify SPI SDTM pipeline and standards CLI ([#2105](https://github.com/fderuiter/imednet-toolkit/issues/2105)) ([a6d0dc4](https://github.com/fderuiter/imednet-toolkit/commit/a6d0dc4294408e91dfd8e0aa7a8010335c2d4f90))
* **security:** enforce asymmetric defaults and key separation in OIDCAuth ([#1950](https://github.com/fderuiter/imednet-toolkit/issues/1950)) ([19a193c](https://github.com/fderuiter/imednet-toolkit/commit/19a193ca6a26457e92839fa32102c03c0f621f67))
* **security:** harden OIDCAuth token emission, expiry, and claim validation ([#2140](https://github.com/fderuiter/imednet-toolkit/issues/2140)) ([e873166](https://github.com/fderuiter/imednet-toolkit/commit/e873166a0d966fdf40831f3dcb43f1ff7209c1c1))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** mask sensitive Variable labels in pandas CSV exports ([#2163](https://github.com/fderuiter/imednet-toolkit/issues/2163)) ([6e14ef3](https://github.com/fderuiter/imednet-toolkit/commit/6e14ef349409c7debb150b5a85aaaf614c7be954))
* **security:** migrate datadict XML parsing to defusedxml ([#1654](https://github.com/fderuiter/imednet-toolkit/issues/1654)) ([2c53cad](https://github.com/fderuiter/imednet-toolkit/commit/2c53cad8c0680fe0f6dd882e5748e1fdd71ff765))
* **security:** normalize field keys in SensitivityRegistry to protect PHI ([#1722](https://github.com/fderuiter/imednet-toolkit/issues/1722)) ([741c477](https://github.com/fderuiter/imednet-toolkit/commit/741c4775c240964b6dc01bde85a9b27723f994ea))
* **security:** remove format methods from RestrictedAstEvaluator allowlist ([#1956](https://github.com/fderuiter/imednet-toolkit/issues/1956)) ([926306f](https://github.com/fderuiter/imednet-toolkit/commit/926306fa2c2c507dc33304e9fc4e1ae2af8f19e5))
* **security:** replace eval with restricted AST expression evaluation engine ([#1671](https://github.com/fderuiter/imednet-toolkit/issues/1671)) ([dccd8be](https://github.com/fderuiter/imednet-toolkit/commit/dccd8be5f64cdde01b7dc201903f1a3c611e548f))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** unify sink PHI resolution across store origins ([#2170](https://github.com/fderuiter/imednet-toolkit/issues/2170)) ([b4616d7](https://github.com/fderuiter/imednet-toolkit/commit/b4616d784e8f72bc622b1ee1d4f69ff1be7ab32a))
* **security:** validate and encode API path segments strictly ([#1968](https://github.com/fderuiter/imednet-toolkit/issues/1968)) ([78e605b](https://github.com/fderuiter/imednet-toolkit/commit/78e605bea40845d6a3130aafe432091b58357b49))
* **security:** validate SDTM sequence keys before building Neo4j Cypher ([#2028](https://github.com/fderuiter/imednet-toolkit/issues/2028)) ([758605b](https://github.com/fderuiter/imednet-toolkit/commit/758605b7ffb2c985600c2360717e402ec2a241c0))
* selectively resolve job resultUrl diagnostics across TUI, CLI, and UAT ([#2224](https://github.com/fderuiter/imednet-toolkit/issues/2224)) ([73d3f8e](https://github.com/fderuiter/imednet-toolkit/commit/73d3f8ea1c97cb5da30e784c3798e738ca0d2561))
* **simulation:** enforce domain lifecycles in offline simulation ([#1957](https://github.com/fderuiter/imednet-toolkit/issues/1957)) ([f158392](https://github.com/fderuiter/imednet-toolkit/commit/f15839292f0564c3dd50ab5f5be5d0e9d8eba972))
* **simulation:** synthesize study-coherent fixtures and isolate jobs per study ([#2041](https://github.com/fderuiter/imednet-toolkit/issues/2041)) ([1d1d8e6](https://github.com/fderuiter/imednet-toolkit/commit/1d1d8e6e97f96ab15ad05ce151dbb2e102d84172))
* **simulation:** unify SimulationTransport with REST API contracts ([#2243](https://github.com/fderuiter/imednet-toolkit/issues/2243)) ([9c14cf2](https://github.com/fderuiter/imednet-toolkit/commit/9c14cf221a7101feda750a89204e4127cace4ec3))
* **sinks:** centralize SPI mapping and add direct Neo4j subject-record edges ([#1949](https://github.com/fderuiter/imednet-toolkit/issues/1949)) ([2342129](https://github.com/fderuiter/imednet-toolkit/commit/234212996a823c21c47e35adb9c5bf239de32648))
* **standards:** register concomitant medications aliases in canonical domains ([#1818](https://github.com/fderuiter/imednet-toolkit/issues/1818)) ([ae55528](https://github.com/fderuiter/imednet-toolkit/commit/ae55528b1c4918383c68d514cd5fa792522b14b6))
* **testing:** re-export testing helpers and validate module exports ([#2312](https://github.com/fderuiter/imednet-toolkit/issues/2312)) ([d65917f](https://github.com/fderuiter/imednet-toolkit/commit/d65917f80af4cf749b8cb0db5138c63a93ef77d8))
* **tui:** add focusable split job pane and unify core PHI sanitizer ([#2119](https://github.com/fderuiter/imednet-toolkit/issues/2119)) ([7ec8a03](https://github.com/fderuiter/imednet-toolkit/commit/7ec8a03b549398cd31e642be15780731ca148ff8))
* **tui:** prevent cross-thread logging deadlock and align install guidance ([#2245](https://github.com/fderuiter/imednet-toolkit/issues/2245)) ([a483c33](https://github.com/fderuiter/imednet-toolkit/commit/a483c33da3d47945b778de75f32868b5e8080dda))
* unify batch result normalization and study-scoped PHI masking ([#2238](https://github.com/fderuiter/imednet-toolkit/issues/2238)) ([0cef0d7](https://github.com/fderuiter/imednet-toolkit/commit/0cef0d72921c4d938db58e455986b877b26d3996))
* unify chain sorting and revision invariants ([#2236](https://github.com/fderuiter/imednet-toolkit/issues/2236)) ([98c35eb](https://github.com/fderuiter/imednet-toolkit/commit/98c35ebeb915464a4903bbd2aa6d77b52a58eb3b))
* unify governance context and audit checks ([#2044](https://github.com/fderuiter/imednet-toolkit/issues/2044)) ([bcec554](https://github.com/fderuiter/imednet-toolkit/commit/bcec5541232e4e7be669b38fc3e3ce462ae42712))
* unify grid viewport state, detail modal, and pipe guards ([#2202](https://github.com/fderuiter/imednet-toolkit/issues/2202)) ([af18523](https://github.com/fderuiter/imednet-toolkit/commit/af18523f117b7d43d084384f669fc12838d98134))
* unify opt-in quality gates and optional variable readiness scoring ([#2046](https://github.com/fderuiter/imednet-toolkit/issues/2046)) ([f2c54b8](https://github.com/fderuiter/imednet-toolkit/commit/f2c54b89084f84d6e482ed7eaa2795e529336131))
* unify scoped SDTM, enrichment, and standards contracts ([#2186](https://github.com/fderuiter/imednet-toolkit/issues/2186)) ([564e297](https://github.com/fderuiter/imednet-toolkit/commit/564e2973cc43c4fb99b39209e55fdc1048d7acde))
* unify SDTM, naming convention, and CDISC exchange contracts ([#2205](https://github.com/fderuiter/imednet-toolkit/issues/2205)) ([321ce1e](https://github.com/fderuiter/imednet-toolkit/commit/321ce1e6018218ec175225ba5d6a27dade290ca0))
* unify write normalization, job polling, and SPI contracts ([#2064](https://github.com/fderuiter/imednet-toolkit/issues/2064)) ([8ea23fb](https://github.com/fderuiter/imednet-toolkit/commit/8ea23fb8806d8168a93705b09027ef53fa181334))
* **validation:** canonicalize clinical variable type validators in SchemaCache ([#1916](https://github.com/fderuiter/imednet-toolkit/issues/1916)) ([bfef674](https://github.com/fderuiter/imednet-toolkit/commit/bfef67489c900724822bfa8e5a33f0c1cef287ea))
* **validation:** unify explicit bounds into normalized range checks ([#2241](https://github.com/fderuiter/imednet-toolkit/issues/2241)) ([ed3b0f1](https://github.com/fderuiter/imednet-toolkit/commit/ed3b0f17853870b290317c9b40fe8cca2841087f))
* **validation:** unify validator delegation on validate_record_entry ([#2300](https://github.com/fderuiter/imednet-toolkit/issues/2300)) ([ebc6e7e](https://github.com/fderuiter/imednet-toolkit/commit/ebc6e7e6846ae16bd0764f839f72859398cf3bf3))
* **wizard:** add all-packages flag to setup wizard synchronization ([#1816](https://github.com/fderuiter/imednet-toolkit/issues/1816)) ([dd44e6b](https://github.com/fderuiter/imednet-toolkit/commit/dd44e6bd08490d2956b88bc486bf63637e9ff461))
* **workflows:** harden DuckDB audit timestamps and study isolation ([#2042](https://github.com/fderuiter/imednet-toolkit/issues/2042)) ([aff505e](https://github.com/fderuiter/imednet-toolkit/commit/aff505e132b9389df369b8c1af7684d06ce890b0))
* **workflows:** partition cache by origin with atomic sync ([#2059](https://github.com/fderuiter/imednet-toolkit/issues/2059)) ([5b40d35](https://github.com/fderuiter/imednet-toolkit/commit/5b40d355bfbf84c7e8cec5074cf26fe21419d1a9))
* **workflows:** persist DuckDB ingests with SQL baseline diffs and PHI normalization ([#2196](https://github.com/fderuiter/imednet-toolkit/issues/2196)) ([72bb918](https://github.com/fderuiter/imednet-toolkit/commit/72bb9184e6794590a310d7d9ca6ae802b343a82c))
* **workflows:** pin store origins and gate cache reconciliation ([#2158](https://github.com/fderuiter/imednet-toolkit/issues/2158)) ([3e093f8](https://github.com/fderuiter/imednet-toolkit/commit/3e093f86f5358debf77da666189167ed9f1ecc6b))
* **workflows:** stream sorted SDTM batches with ISO PHI redaction ([#1979](https://github.com/fderuiter/imednet-toolkit/issues/1979)) ([c52d849](https://github.com/fderuiter/imednet-toolkit/commit/c52d849e3ea1b0e9193457e8ed69f95ad2c7a05f))
* **workflows:** synthesize local UAT snapshots and fence running state leases ([#2128](https://github.com/fderuiter/imednet-toolkit/issues/2128)) ([eba52fb](https://github.com/fderuiter/imednet-toolkit/commit/eba52fb31a77ee5a4ca253bba39999b8afbea3c3))
* **workflows:** validate study context with validate_partition_key in ConfigVersionStore ([#1789](https://github.com/fderuiter/imednet-toolkit/issues/1789)) ([3b9009d](https://github.com/fderuiter/imednet-toolkit/commit/3b9009d46ef05ab3418c1dea656342563256e12e))
* **writes:** attach partial summaries to chunked write errors and guard single-job workflows ([#2060](https://github.com/fderuiter/imednet-toolkit/issues/2060)) ([6c8e834](https://github.com/fderuiter/imednet-toolkit/commit/6c8e834bad99d18dc4ab99fec40f7f868b01ded7))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* cache SDTM lineage in stream transactions ([#2208](https://github.com/fderuiter/imednet-toolkit/issues/2208)) ([b082a63](https://github.com/fderuiter/imednet-toolkit/commit/b082a63fad9f58f4ca5316a83109b67500734045))
* **cdisc:** split Dataset-JSON metadata schema validation from row checks ([#2319](https://github.com/fderuiter/imednet-toolkit/issues/2319)) ([23e40fd](https://github.com/fderuiter/imednet-toolkit/commit/23e40fd94c16024ee3399c3a2ba116e9e3833b09))
* **cdisc:** validate ODM archive once and cache XSD schema ([#2271](https://github.com/fderuiter/imednet-toolkit/issues/2271)) ([b1ec59e](https://github.com/fderuiter/imednet-toolkit/commit/b1ec59e3e2861d0978163fb6aec27ecdaafc80c4))
* **cli:** defer heavy CLI imports via PEP 562 and function-local loading ([#2295](https://github.com/fderuiter/imednet-toolkit/issues/2295)) ([55b046f](https://github.com/fderuiter/imednet-toolkit/commit/55b046fb6b239b5a3fa157933481f0c8dc2e1a59))
* **core:** bound filtered get calls with limit=1 and stream unfiltered lookups ([#2324](https://github.com/fderuiter/imednet-toolkit/issues/2324)) ([6c6ae20](https://github.com/fderuiter/imednet-toolkit/commit/6c6ae20e301c2cdfdf0f1a8fc436ecec76590fab))
* **core:** bypass recursive traversal for empty enrichment rule sets ([#1790](https://github.com/fderuiter/imednet-toolkit/issues/1790)) ([56f3217](https://github.com/fderuiter/imednet-toolkit/commit/56f32173edf68ee959d9b7cb2cbd730a74c5c26a))
* **core:** cache field metadata and share default enrichment pipeline ([#1877](https://github.com/fderuiter/imednet-toolkit/issues/1877)) ([5b7aef0](https://github.com/fderuiter/imednet-toolkit/commit/5b7aef02c59900df1a0c22061c8b755136fc3836))
* **core:** cache model field metadata for drift detection ([#1792](https://github.com/fderuiter/imednet-toolkit/issues/1792)) ([bfef317](https://github.com/fderuiter/imednet-toolkit/commit/bfef3171016b71005f9348221eaa84deb401404d))
* **core:** hoist parser lookup and bypass redundant strict-mode context churn ([#2315](https://github.com/fderuiter/imednet-toolkit/issues/2315)) ([2a4ced4](https://github.com/fderuiter/imednet-toolkit/commit/2a4ced4e205e4165e6452845da3151c01562f5c4))
* **core:** memoize field key normalization in security registry ([#1786](https://github.com/fderuiter/imednet-toolkit/issues/1786)) ([296ddce](https://github.com/fderuiter/imednet-toolkit/commit/296ddced9708056732a296746ab4ac0a8739590f))
* **core:** memoize snake case conversions in record enrichment ([#1718](https://github.com/fderuiter/imednet-toolkit/issues/1718)) ([1364d3d](https://github.com/fderuiter/imednet-toolkit/commit/1364d3d67c0785adb8f6effb718046a53dca13ed))
* **core:** pre-index fallback rules and cache PHI checks ([#2274](https://github.com/fderuiter/imednet-toolkit/issues/2274)) ([ca5a12f](https://github.com/fderuiter/imednet-toolkit/commit/ca5a12ffa44f553f21bb9ac63271e6c7138b1d6e))
* **core:** push fast-path validation into Pydantic Rust schemas with cached enum lookup ([#2322](https://github.com/fderuiter/imednet-toolkit/issues/2322)) ([b942a92](https://github.com/fderuiter/imednet-toolkit/commit/b942a92bf5b5339230abb7f179015bbab1d009df))
* **core:** single-pass sanitization with key caching and delimiter fast paths ([#2303](https://github.com/fderuiter/imednet-toolkit/issues/2303)) ([4320521](https://github.com/fderuiter/imednet-toolkit/commit/4320521e950e221819a7c0336bb6d9968409cac1))
* **datadict:** cache CDISC PHI sensitivity checks per registry and export ([#2317](https://github.com/fderuiter/imednet-toolkit/issues/2317)) ([f5681c7](https://github.com/fderuiter/imednet-toolkit/commit/f5681c7584b16a2bbeeae234880d01aa49296046))
* **datadict:** deduplicate Dataset-JSON validation with cached schema validator ([#2272](https://github.com/fderuiter/imednet-toolkit/issues/2272)) ([3e59790](https://github.com/fderuiter/imednet-toolkit/commit/3e5979075874e59d2b5224d3f02d0b32cca29f79))
* **datadict:** eliminate quadratic ODM XML emission scaling ([#2339](https://github.com/fderuiter/imednet-toolkit/issues/2339)) ([7d347d8](https://github.com/fderuiter/imednet-toolkit/commit/7d347d89e839b90c4881384296422812feaf211b))
* **export:** coordinate single-pass preparation across tabular exports ([#2067](https://github.com/fderuiter/imednet-toolkit/issues/2067)) ([658ae5e](https://github.com/fderuiter/imednet-toolkit/commit/658ae5ecc4c78aed899c666bb6511954ecdb4542))
* **export:** prefetch variable metadata in DuckDB form export ([#1668](https://github.com/fderuiter/imednet-toolkit/issues/1668)) ([0b57cd7](https://github.com/fderuiter/imednet-toolkit/commit/0b57cd7a6a16b408f9b8fa98466ec52f43473155))
* **export:** stream study records once across per-form exports ([#1996](https://github.com/fderuiter/imednet-toolkit/issues/1996)) ([3fec197](https://github.com/fderuiter/imednet-toolkit/commit/3fec1974fecc1f27f55c220aefc744910cbe2d8a))
* index open queries once and parallelize UAT verification requests ([#2109](https://github.com/fderuiter/imednet-toolkit/issues/2109)) ([3ac1bff](https://github.com/fderuiter/imednet-toolkit/commit/3ac1bff909c08145527e7526c70d6b40b6154a51))
* **models:** add Python fast paths to base normalizers ([#2111](https://github.com/fderuiter/imednet-toolkit/issues/2111)) ([ed7dea1](https://github.com/fderuiter/imednet-toolkit/commit/ed7dea1eb5a9308789a41fc39014df29cfa6ce12))
* precompile form validation constraints and logic rules ([#2310](https://github.com/fderuiter/imednet-toolkit/issues/2310)) ([6eec0b7](https://github.com/fderuiter/imednet-toolkit/commit/6eec0b7ae3f72327172be46964afff5f22d7feb8))
* raise bulk page size to 500 and add bounded async page prefetching ([#2307](https://github.com/fderuiter/imednet-toolkit/issues/2307)) ([7eef59c](https://github.com/fderuiter/imednet-toolkit/commit/7eef59cf021cee2f5f5034aeab80718ed9cdf1fe))
* **sinks:** batch SDTM composite key deletes with chunked parameterized queries ([#2277](https://github.com/fderuiter/imednet-toolkit/issues/2277)) ([d4a6ea1](https://github.com/fderuiter/imednet-toolkit/commit/d4a6ea1f1c57b0e7ec32a832444f14ed567f28cd))
* **sinks:** streamline warehouse Arrow conversion to single-pass checks ([#1952](https://github.com/fderuiter/imednet-toolkit/issues/1952)) ([40197f6](https://github.com/fderuiter/imednet-toolkit/commit/40197f6daf6e7723d2430671bff3e85ae9259cc3))
* **warehouse:** fuse batch mapping and post-processing into columnar Arrow builder ([#2320](https://github.com/fderuiter/imednet-toolkit/issues/2320)) ([938535b](https://github.com/fderuiter/imednet-toolkit/commit/938535bf4bab0ea2dd176a2e725039c5a968c5aa))
* **workflows,sinks:** memoize SQLite config store metadata and reuse sink mappers ([#2112](https://github.com/fderuiter/imednet-toolkit/issues/2112)) ([14bec22](https://github.com/fderuiter/imednet-toolkit/commit/14bec22a4df38a8f6f672656550d6455fef42c78))
* **workflows:** consolidate Airflow study checkpoints into one Variable ([#2057](https://github.com/fderuiter/imednet-toolkit/issues/2057)) ([ca7fdad](https://github.com/fderuiter/imednet-toolkit/commit/ca7fdad18b1299433b3166aed11412c8d8921250))


### Documentation

* add autodoc descriptor hooks and curated core reference ([#1946](https://github.com/fderuiter/imednet-toolkit/issues/1946)) ([a3ae3c5](https://github.com/fderuiter/imednet-toolkit/commit/a3ae3c5dbf17fa450ad6a8dd6ea4b427dd3cc09e))
* align domain vocabulary across interfaces and models ([#1666](https://github.com/fderuiter/imednet-toolkit/issues/1666)) ([712409b](https://github.com/fderuiter/imednet-toolkit/commit/712409b7de232cdd710d4073bab4dd8276a77e9b))
* curate example wrappers, MyST changelogs, and maintainer sidebars ([#2019](https://github.com/fderuiter/imednet-toolkit/issues/2019)) ([5d78db0](https://github.com/fderuiter/imednet-toolkit/commit/5d78db024682254a6975d8f947d7b7706bf46a9d))
* curate README routes, wheel metadata, and validation gates ([#2045](https://github.com/fderuiter/imednet-toolkit/issues/2045)) ([17e94e4](https://github.com/fderuiter/imednet-toolkit/commit/17e94e4fbab0953f66dccdf4c79079947f08b7d6))
* integrate linkcheck builder and repair broken links ([#1699](https://github.com/fderuiter/imednet-toolkit/issues/1699)) ([56d15b2](https://github.com/fderuiter/imednet-toolkit/commit/56d15b29f9e859cf66b88103ef8c8acee2804d63))
* update clinical guides and add runtime parity gates ([#2198](https://github.com/fderuiter/imednet-toolkit/issues/2198)) ([94e01a9](https://github.com/fderuiter/imednet-toolkit/commit/94e01a92db3b9d84d17153f113143e939d746552))

## [1.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v1.1.0...imednet-v1.2.0) (2026-11-23)


### Features

* add AST stub generator and MockTransport contract suite ([ca21dd9](https://github.com/fderuiter/imednet-toolkit/commit/ca21dd973944c6956ead654fa90105aebf93b067))
* add CLI server filters and bounded fetches ([#1887](https://github.com/fderuiter/imednet-toolkit/issues/1887)) ([4a9f24b](https://github.com/fderuiter/imednet-toolkit/commit/4a9f24b2cdd37059e95ac229da878537506ec9d1))
* add native form DataFrame export ([#1809](https://github.com/fderuiter/imednet-toolkit/issues/1809)) ([b052887](https://github.com/fderuiter/imednet-toolkit/commit/b05288769b8a3f6ce6d9e1d1268bb8f5c7cae822))
* add native to_dataframe methods to visits, intervals, and sites endpoints ([#1823](https://github.com/fderuiter/imednet-toolkit/issues/1823)) ([c979d86](https://github.com/fderuiter/imednet-toolkit/commit/c979d86acfc61dc4b64c254ce00a151e481e8c0f))
* add symmetric CSV upsert and schema-aware CLI dry-run ([#2026](https://github.com/fderuiter/imednet-toolkit/issues/2026)) ([c8bb983](https://github.com/fderuiter/imednet-toolkit/commit/c8bb983c0cee63ecaf5e9f2202c712491a0dd351))
* add tabular record import and CLI write commands ([#1978](https://github.com/fderuiter/imednet-toolkit/issues/1978)) ([358fbb9](https://github.com/fderuiter/imednet-toolkit/commit/358fbb9191035135056cd9513bdeaa281cb4ffe0))
* **airflow:** add provider metadata, deferrable trigger, and SDK parity ([#2004](https://github.com/fderuiter/imednet-toolkit/issues/2004)) ([2763e22](https://github.com/fderuiter/imednet-toolkit/commit/2763e22cfe08226230345de354731620d22909cf))
* centralize batch coordination and job error diagnostics ([#1909](https://github.com/fderuiter/imednet-toolkit/issues/1909)) ([20232c6](https://github.com/fderuiter/imednet-toolkit/commit/20232c6729f185cf7941cf9585ba1bd9ec089dcb))
* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* **cli:** add horizontal grid scrolling and full detail inspection ([#1884](https://github.com/fderuiter/imednet-toolkit/issues/1884)) ([b51776c](https://github.com/fderuiter/imednet-toolkit/commit/b51776c6b1af465b5096fd5aef0b05b744e71268))
* **cli:** add modular terminal interface plugin with dynamic discovery ([#1842](https://github.com/fderuiter/imednet-toolkit/issues/1842)) ([e4d5070](https://github.com/fderuiter/imednet-toolkit/commit/e4d50708f828befc900e0d4be35141d2dbd878e7))
* **cli:** add record data filter helper and study_key filter guards ([#1934](https://github.com/fderuiter/imednet-toolkit/issues/1934)) ([dc25fcd](https://github.com/fderuiter/imednet-toolkit/commit/dc25fcd4a57a0c5f2a83f6f7976dd81e13a0d13d))
* **cli:** add users and codings subparsers with filter flags ([#1827](https://github.com/fderuiter/imednet-toolkit/issues/1827)) ([884dd01](https://github.com/fderuiter/imednet-toolkit/commit/884dd018a6161a1eadb7297feb5da5f9fb0fa11a))
* **cli:** add visits subparser and command handlers ([#1815](https://github.com/fderuiter/imednet-toolkit/issues/1815)) ([19f2ed9](https://github.com/fderuiter/imednet-toolkit/commit/19f2ed9182c556b8fea4be3e91db8d16111aed0f))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* **cli:** implement live ANSI terminal progress rendering with poller integration ([#1852](https://github.com/fderuiter/imednet-toolkit/issues/1852)) ([9ea62ef](https://github.com/fderuiter/imednet-toolkit/commit/9ea62ef13339f034e983d8af5b7ba1e1b2048408))
* **cli:** register forms subparser with list command ([#1798](https://github.com/fderuiter/imednet-toolkit/issues/1798)) ([723cb85](https://github.com/fderuiter/imednet-toolkit/commit/723cb85eac7669416ec4209bda1b4e54287f677f))
* **cli:** unify model-aware CLI filtering and scalar coercion ([#1931](https://github.com/fderuiter/imednet-toolkit/issues/1931)) ([fd60c2b](https://github.com/fderuiter/imednet-toolkit/commit/fd60c2bff18bc9f16cce00176663f4063d76c181))
* **core:** add DataFrame export to variable endpoints ([#1803](https://github.com/fderuiter/imednet-toolkit/issues/1803)) ([362accb](https://github.com/fderuiter/imednet-toolkit/commit/362accb751868753d88fa6aa7eaec4b7d10bf97e))
* **core:** add query dataframe export matching castor ([#1794](https://github.com/fderuiter/imednet-toolkit/issues/1794)) ([c6514b8](https://github.com/fderuiter/imednet-toolkit/commit/c6514b891658a09251758a89000903afd247065e))
* **core:** bundle postman spec in wheel and resolve via package resources ([#1781](https://github.com/fderuiter/imednet-toolkit/issues/1781)) ([2e920ea](https://github.com/fderuiter/imednet-toolkit/commit/2e920eaf4fadf5010de98fdb3f16eebae8bbfce2))
* **core:** preserve SDTM attributes in CDISC ODM export ([#1784](https://github.com/fderuiter/imednet-toolkit/issues/1784)) ([f80a7b5](https://github.com/fderuiter/imednet-toolkit/commit/f80a7b5acf340964a1de8fe1bb0b64208b007fe1))
* **core:** validate filter syntax and connector rules client-side ([#1779](https://github.com/fderuiter/imednet-toolkit/issues/1779)) ([880fc4e](https://github.com/fderuiter/imednet-toolkit/commit/880fc4e96cd1d27ce25808344edda7dd63dcb12b))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* embed lifecycle invariants in domain models and stores ([#1915](https://github.com/fderuiter/imednet-toolkit/issues/1915)) ([2154ff4](https://github.com/fderuiter/imednet-toolkit/commit/2154ff4479fcee63d70d55407694af3e1d7e3ab9))
* **endpoints:** introduce list-only EDC endpoints with strict validation ([#1856](https://github.com/fderuiter/imednet-toolkit/issues/1856)) ([154dcd1](https://github.com/fderuiter/imednet-toolkit/commit/154dcd18bc142a7445c0f15b654ed5db8c971504))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* interactive keyboard data grid with side panel inspection ([#1841](https://github.com/fderuiter/imednet-toolkit/issues/1841)) ([ec7aa0a](https://github.com/fderuiter/imednet-toolkit/commit/ec7aa0abe52b10f5d02ca79bcb5f92dc968082a2))
* **models:** generate overloaded constructor stubs for aliased models ([#2011](https://github.com/fderuiter/imednet-toolkit/issues/2011)) ([5d71610](https://github.com/fderuiter/imednet-toolkit/commit/5d7161080e0d56267b702ed88bbb6225bbabafa8))
* override get in studies operation definition ([#1854](https://github.com/fderuiter/imednet-toolkit/issues/1854)) ([dbfd03a](https://github.com/fderuiter/imednet-toolkit/commit/dbfd03aff8897ba7881cf5786bc506f21ae75170))
* **simulation:** add contract routes, filter operators, and pagination envelopes ([#1905](https://github.com/fderuiter/imednet-toolkit/issues/1905)) ([66e8f7a](https://github.com/fderuiter/imednet-toolkit/commit/66e8f7a7d3bd605d0f1b1b6524e0b65c94b28755))
* **spi:** introduce formal SPI sink_base and dynamic entry point discovery ([#1773](https://github.com/fderuiter/imednet-toolkit/issues/1773)) ([f5817de](https://github.com/fderuiter/imednet-toolkit/commit/f5817de89f43a6f0916cfb8604e1f55c7c2afca7))
* **tui:** add inline job detail pane and default PHI masking ([#2034](https://github.com/fderuiter/imednet-toolkit/issues/2034)) ([059cc10](https://github.com/fderuiter/imednet-toolkit/commit/059cc1022a32717558d79cff9b8b7bf1ae2ba694))
* unify DataDictionary validation with XML rule evaluator ([#1913](https://github.com/fderuiter/imednet-toolkit/issues/1913)) ([2595f8e](https://github.com/fderuiter/imednet-toolkit/commit/2595f8e43ccf70f03dbe94ae3200143cdbfefb19))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))
* **users:** add native DataFrame export for user endpoints ([#1860](https://github.com/fderuiter/imednet-toolkit/issues/1860)) ([53e375e](https://github.com/fderuiter/imednet-toolkit/commit/53e375eb0ca7be693deca45aae1830cb75d46b6d))
* **workflows:** bridge QueryManagementWorkflow to TriageStore with schema v2 ([#1977](https://github.com/fderuiter/imednet-toolkit/issues/1977)) ([62e5694](https://github.com/fderuiter/imednet-toolkit/commit/62e56947ab9a78b04d0c4381479a957543b9de88))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))


### Bug Fixes

* **airflow:** use Airflow Variable checkpoints and verify Job resultUrl ([#1995](https://github.com/fderuiter/imednet-toolkit/issues/1995)) ([ce2e65c](https://github.com/fderuiter/imednet-toolkit/commit/ce2e65c14ce46ad999d80498d4f78d9d0fcbc7d2))
* align filters, exports, and DuckDB revision schemas ([478f0fb](https://github.com/fderuiter/imednet-toolkit/commit/478f0fb44d34ffba811cfe816bc2865848106582))
* align sink showcases and enforce symbol-level showcase validation ([#1920](https://github.com/fderuiter/imednet-toolkit/issues/1920)) ([0536005](https://github.com/fderuiter/imednet-toolkit/commit/053600566fd550f3379edd35a3ce4d04125e2994))
* **auth:** enforce cryptographic signature and claims verification in OIDCAuth ([#1801](https://github.com/fderuiter/imednet-toolkit/issues/1801)) ([87f2881](https://github.com/fderuiter/imednet-toolkit/commit/87f28811e15e634b612f849403d91d5c02bfa255))
* **cli,tui:** unify TTY policy, contrast badges, and TUI layout ([#1994](https://github.com/fderuiter/imednet-toolkit/issues/1994)) ([a1afe02](https://github.com/fderuiter/imednet-toolkit/commit/a1afe024e6441143c33dae3ba1bee7a6c2d28a09))
* **cli:** refine grid truncation recovery and panel controls ([#1963](https://github.com/fderuiter/imednet-toolkit/issues/1963)) ([0546b25](https://github.com/fderuiter/imednet-toolkit/commit/0546b2514a406d41bda64519a0d531ca0a9256f8))
* **cli:** support Unicode display widths, UTF-8 search, and control-char sanitization ([#1939](https://github.com/fderuiter/imednet-toolkit/issues/1939)) ([0c80439](https://github.com/fderuiter/imednet-toolkit/commit/0c8043900d124991513987fe9833a4d0b98c9813))
* **cli:** thread endpoint filter allowlists through CLI preflight ([bee7d00](https://github.com/fderuiter/imednet-toolkit/commit/bee7d00fcc205c4acfdcdd256a3d0eb2a391d859))
* **cli:** unify CLI contracts in core SPI ([#1960](https://github.com/fderuiter/imednet-toolkit/issues/1960)) ([7f0c9fa](https://github.com/fderuiter/imednet-toolkit/commit/7f0c9fa742facb4c72c5beeae2ef9adc90434d82))
* **cli:** unify CLI output and format contracts via SPI ([#1987](https://github.com/fderuiter/imednet-toolkit/issues/1987)) ([2caa9c6](https://github.com/fderuiter/imednet-toolkit/commit/2caa9c6c14a61b73739bba133fdb222e1b217b97))
* **cli:** unify terminal policy with opt-out interactive mode ([#1888](https://github.com/fderuiter/imednet-toolkit/issues/1888)) ([066801e](https://github.com/fderuiter/imednet-toolkit/commit/066801e349af5b96b543b7e261aad7b06c9d879e))
* **core,airflow:** guard optional pandas import and stabilize Airflow 3.4 CI suites ([#2005](https://github.com/fderuiter/imednet-toolkit/issues/2005)) ([b0e99ff](https://github.com/fderuiter/imednet-toolkit/commit/b0e99ff852d5e19c3d88b5d312a0a4cb39da344f))
* **core:** add fail-fast pandas preflight to endpoint DataFrame exports ([#1866](https://github.com/fderuiter/imednet-toolkit/issues/1866)) ([6fb8f0e](https://github.com/fderuiter/imednet-toolkit/commit/6fb8f0e34fc37fa1516a59eb1afe6c61a6d81ec8))
* **core:** align dynamic stubs and endpoint contracts ([#1967](https://github.com/fderuiter/imednet-toolkit/issues/1967)) ([429b69c](https://github.com/fderuiter/imednet-toolkit/commit/429b69c68b23896e18962b83cea88c9d649aa56a))
* **core:** preserve DefaultRetryPolicy for SDK retry arguments ([#1917](https://github.com/fderuiter/imednet-toolkit/issues/1917)) ([ef8733e](https://github.com/fderuiter/imednet-toolkit/commit/ef8733e5429f5ec3e6d4bc232a564f6b02d88a7c))
* **core:** restrict evaluator method calls to safe allowlist ([#1806](https://github.com/fderuiter/imednet-toolkit/issues/1806)) ([980cb31](https://github.com/fderuiter/imednet-toolkit/commit/980cb315882a9c5df17429beb09e8524f3e339fd))
* **core:** scope circuit breakers with probe leases ([#1965](https://github.com/fderuiter/imednet-toolkit/issues/1965)) ([025dd10](https://github.com/fderuiter/imednet-toolkit/commit/025dd10fb4c602339cee317cb0a5444e073088e1))
* **core:** synchronize workflow plugin contract and documentation ([#1799](https://github.com/fderuiter/imednet-toolkit/issues/1799)) ([29e1366](https://github.com/fderuiter/imednet-toolkit/commit/29e13668c2f5dc4e216ade51f6ffa4fd413f83e9))
* **datadict:** discriminate file targets in CDISC ODM and REDCap loaders ([#1800](https://github.com/fderuiter/imednet-toolkit/issues/1800)) ([db05ec7](https://github.com/fderuiter/imednet-toolkit/commit/db05ec771050779759eb980f68280f9fc0f5a278))
* **datadict:** guard LogicTreeEvaluator regex rules against ReDoS ([#2055](https://github.com/fderuiter/imednet-toolkit/issues/2055)) ([69ca40c](https://github.com/fderuiter/imednet-toolkit/commit/69ca40c62fc0c417d4bafa71b491b55ff14db6e4))
* **datadict:** normalize loaders and preserve ODM v1.0 fidelity ([#1906](https://github.com/fderuiter/imednet-toolkit/issues/1906)) ([265473e](https://github.com/fderuiter/imednet-toolkit/commit/265473e52ec644002359386f99a99c25ba71d846))
* **datadict:** share matching ODM definitions and qualify divergences ([#1921](https://github.com/fderuiter/imednet-toolkit/issues/1921)) ([62c147b](https://github.com/fderuiter/imednet-toolkit/commit/62c147beb0a1503b336b378f52a3eb4236bb751c))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* **docs:** preserve runtime metadata and scope canonical autodoc ([#1933](https://github.com/fderuiter/imednet-toolkit/issues/1933)) ([e68fa9b](https://github.com/fderuiter/imednet-toolkit/commit/e68fa9b896e99049c16533a1f4549393e3cb4ff0))
* enforce endpoint filter registries and list-only contracts ([#1893](https://github.com/fderuiter/imednet-toolkit/issues/1893)) ([ed927c0](https://github.com/fderuiter/imednet-toolkit/commit/ed927c0f67f9983cc1ba38fb0b0b5df95358ea87))
* **errors:** propagate diagnostic context and token-aware redaction ([#2012](https://github.com/fderuiter/imednet-toolkit/issues/2012)) ([0fe406c](https://github.com/fderuiter/imednet-toolkit/commit/0fe406c30e1efcba717e4bc05a7a36701db45ea4))
* **export:** reconcile incremental exports directly in destination files ([#1964](https://github.com/fderuiter/imednet-toolkit/issues/1964)) ([f8a7758](https://github.com/fderuiter/imednet-toolkit/commit/f8a775886c2c94910ac9853afc0f1266b318ac18))
* **integrations:** cap quality-gate watermarks and harden incremental syncs ([#2003](https://github.com/fderuiter/imednet-toolkit/issues/2003)) ([7c8d933](https://github.com/fderuiter/imednet-toolkit/commit/7c8d9339b6c9c04d50b975cfa9f3a16d7226ac2b))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* normalize pagination bounds and filters in endpoint strategies ([#1918](https://github.com/fderuiter/imednet-toolkit/issues/1918)) ([add6048](https://github.com/fderuiter/imednet-toolkit/commit/add6048a46fb53011dc1b97c23328d961765d851))
* parse nested metadata.error envelopes and dispatch upstream error codes ([#1885](https://github.com/fderuiter/imednet-toolkit/issues/1885)) ([a9aca28](https://github.com/fderuiter/imednet-toolkit/commit/a9aca280555b534b61c58ac2424de649cd0d38bd))
* pass resolved Config and scope HTTP client lifecycles ([#1929](https://github.com/fderuiter/imednet-toolkit/issues/1929)) ([ff6775b](https://github.com/fderuiter/imednet-toolkit/commit/ff6775b444dac188d128533afa0e5cdc87c48f14))
* preserve uncommitted watermarks, recover stale leases, and chain sanitized batch causes ([#1955](https://github.com/fderuiter/imednet-toolkit/issues/1955)) ([cc69622](https://github.com/fderuiter/imednet-toolkit/commit/cc696223e5e0e3e4196f4c76f7ee0ce8f967c523))
* resolve Airflow destination connections and merge Snowflake batches ([c2a1b79](https://github.com/fderuiter/imednet-toolkit/commit/c2a1b7955b86c5c58e9339a80ffd90f3ddf94c07))
* scope HTTP auth, isolate circuit breakers, and make job pollers cooperative ([#1947](https://github.com/fderuiter/imednet-toolkit/issues/1947)) ([e15e872](https://github.com/fderuiter/imednet-toolkit/commit/e15e8724825bae66d8a03bc0f2522e3bf1e9ffde))
* **security:** enforce asymmetric defaults and key separation in OIDCAuth ([#1950](https://github.com/fderuiter/imednet-toolkit/issues/1950)) ([19a193c](https://github.com/fderuiter/imednet-toolkit/commit/19a193ca6a26457e92839fa32102c03c0f621f67))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** remove format methods from RestrictedAstEvaluator allowlist ([#1956](https://github.com/fderuiter/imednet-toolkit/issues/1956)) ([926306f](https://github.com/fderuiter/imednet-toolkit/commit/926306fa2c2c507dc33304e9fc4e1ae2af8f19e5))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** validate and encode API path segments strictly ([#1968](https://github.com/fderuiter/imednet-toolkit/issues/1968)) ([78e605b](https://github.com/fderuiter/imednet-toolkit/commit/78e605bea40845d6a3130aafe432091b58357b49))
* **security:** validate SDTM sequence keys before building Neo4j Cypher ([#2028](https://github.com/fderuiter/imednet-toolkit/issues/2028)) ([758605b](https://github.com/fderuiter/imednet-toolkit/commit/758605b7ffb2c985600c2360717e402ec2a241c0))
* **simulation:** enforce domain lifecycles in offline simulation ([#1957](https://github.com/fderuiter/imednet-toolkit/issues/1957)) ([f158392](https://github.com/fderuiter/imednet-toolkit/commit/f15839292f0564c3dd50ab5f5be5d0e9d8eba972))
* **sinks:** centralize SPI mapping and add direct Neo4j subject-record edges ([#1949](https://github.com/fderuiter/imednet-toolkit/issues/1949)) ([2342129](https://github.com/fderuiter/imednet-toolkit/commit/234212996a823c21c47e35adb9c5bf239de32648))
* **standards:** register concomitant medications aliases in canonical domains ([#1818](https://github.com/fderuiter/imednet-toolkit/issues/1818)) ([ae55528](https://github.com/fderuiter/imednet-toolkit/commit/ae55528b1c4918383c68d514cd5fa792522b14b6))
* unify governance context and audit checks ([#2044](https://github.com/fderuiter/imednet-toolkit/issues/2044)) ([bcec554](https://github.com/fderuiter/imednet-toolkit/commit/bcec5541232e4e7be669b38fc3e3ce462ae42712))
* unify opt-in quality gates and optional variable readiness scoring ([#2046](https://github.com/fderuiter/imednet-toolkit/issues/2046)) ([f2c54b8](https://github.com/fderuiter/imednet-toolkit/commit/f2c54b89084f84d6e482ed7eaa2795e529336131))
* **validation:** canonicalize clinical variable type validators in SchemaCache ([#1916](https://github.com/fderuiter/imednet-toolkit/issues/1916)) ([bfef674](https://github.com/fderuiter/imednet-toolkit/commit/bfef67489c900724822bfa8e5a33f0c1cef287ea))
* **wizard:** add all-packages flag to setup wizard synchronization ([#1816](https://github.com/fderuiter/imednet-toolkit/issues/1816)) ([dd44e6b](https://github.com/fderuiter/imednet-toolkit/commit/dd44e6bd08490d2956b88bc486bf63637e9ff461))
* **workflows:** stream sorted SDTM batches with ISO PHI redaction ([#1979](https://github.com/fderuiter/imednet-toolkit/issues/1979)) ([c52d849](https://github.com/fderuiter/imednet-toolkit/commit/c52d849e3ea1b0e9193457e8ed69f95ad2c7a05f))
* **workflows:** validate study context with validate_partition_key in ConfigVersionStore ([#1789](https://github.com/fderuiter/imednet-toolkit/issues/1789)) ([3b9009d](https://github.com/fderuiter/imednet-toolkit/commit/3b9009d46ef05ab3418c1dea656342563256e12e))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* **core:** bypass recursive traversal for empty enrichment rule sets ([#1790](https://github.com/fderuiter/imednet-toolkit/issues/1790)) ([56f3217](https://github.com/fderuiter/imednet-toolkit/commit/56f32173edf68ee959d9b7cb2cbd730a74c5c26a))
* **core:** cache field metadata and share default enrichment pipeline ([#1877](https://github.com/fderuiter/imednet-toolkit/issues/1877)) ([5b7aef0](https://github.com/fderuiter/imednet-toolkit/commit/5b7aef02c59900df1a0c22061c8b755136fc3836))
* **core:** cache model field metadata for drift detection ([#1792](https://github.com/fderuiter/imednet-toolkit/issues/1792)) ([bfef317](https://github.com/fderuiter/imednet-toolkit/commit/bfef3171016b71005f9348221eaa84deb401404d))
* **core:** memoize field key normalization in security registry ([#1786](https://github.com/fderuiter/imednet-toolkit/issues/1786)) ([296ddce](https://github.com/fderuiter/imednet-toolkit/commit/296ddced9708056732a296746ab4ac0a8739590f))
* **export:** stream study records once across per-form exports ([#1996](https://github.com/fderuiter/imednet-toolkit/issues/1996)) ([3fec197](https://github.com/fderuiter/imednet-toolkit/commit/3fec1974fecc1f27f55c220aefc744910cbe2d8a))
* **sinks:** streamline warehouse Arrow conversion to single-pass checks ([#1952](https://github.com/fderuiter/imednet-toolkit/issues/1952)) ([40197f6](https://github.com/fderuiter/imednet-toolkit/commit/40197f6daf6e7723d2430671bff3e85ae9259cc3))


### Documentation

* add autodoc descriptor hooks and curated core reference ([#1946](https://github.com/fderuiter/imednet-toolkit/issues/1946)) ([a3ae3c5](https://github.com/fderuiter/imednet-toolkit/commit/a3ae3c5dbf17fa450ad6a8dd6ea4b427dd3cc09e))
* curate example wrappers, MyST changelogs, and maintainer sidebars ([#2019](https://github.com/fderuiter/imednet-toolkit/issues/2019)) ([5d78db0](https://github.com/fderuiter/imednet-toolkit/commit/5d78db024682254a6975d8f947d7b7706bf46a9d))

## [1.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v1.0.0...imednet-v1.1.0) (2026-11-16)


### Features

* add Demographics and Vital Signs profiles and reporting models ([#1746](https://github.com/fderuiter/imednet-toolkit/issues/1746)) ([228becb](https://github.com/fderuiter/imednet-toolkit/commit/228becb8c490bcd58020e98dcff173e39caa5760))
* add label and hierarchy flags to cli export ([#1731](https://github.com/fderuiter/imednet-toolkit/issues/1731)) ([320a21f](https://github.com/fderuiter/imednet-toolkit/commit/320a21f15c33b54ff5b45ac37483710d736021aa))
* **core:** implement built-in simulation transport and in-memory fixture state ([#1735](https://github.com/fderuiter/imednet-toolkit/issues/1735)) ([193ea00](https://github.com/fderuiter/imednet-toolkit/commit/193ea008c01545b3c562e66f3bef6c5f3580d7b5))
* integrate typed job polling and CLI JSON contracts ([#1750](https://github.com/fderuiter/imednet-toolkit/issues/1750)) ([72e8957](https://github.com/fderuiter/imednet-toolkit/commit/72e8957959159467c22875757526ac0d232e5a38))
* native CDISC ODM XML serialization and SDTM domain mapper ([#1745](https://github.com/fderuiter/imednet-toolkit/issues/1745)) ([426723d](https://github.com/fderuiter/imednet-toolkit/commit/426723d8bb1b5c95843fb81960ad3ccdafc95147))
* **standards:** implement CDASH and SDTM deterministic normalization engine ([#1744](https://github.com/fderuiter/imednet-toolkit/issues/1744)) ([c1ba240](https://github.com/fderuiter/imednet-toolkit/commit/c1ba240565c08f7fb04563fc95b896e729990018))
* **subjects:** add to_dataframe export to subjects endpoints ([#1728](https://github.com/fderuiter/imednet-toolkit/issues/1728)) ([3804979](https://github.com/fderuiter/imednet-toolkit/commit/38049795dfeabf185f9c92bee5d67a9343b44faf))


### Bug Fixes

* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* **cli:** defer dotenv loading with environment guards ([#1727](https://github.com/fderuiter/imednet-toolkit/issues/1727)) ([1f71b1c](https://github.com/fderuiter/imednet-toolkit/commit/1f71b1c76c6d3ced8451143b53c423e2ce15c89b))
* **cli:** silently load dotenv lazily in SDK context ([#1729](https://github.com/fderuiter/imednet-toolkit/issues/1729)) ([5ce027a](https://github.com/fderuiter/imednet-toolkit/commit/5ce027a73ae209795ee283f6233e40c0afb1fd16))
* **core:** preserve CDISC ODM SDTM attributes in data dictionary ([#1743](https://github.com/fderuiter/imednet-toolkit/issues/1743)) ([33327cc](https://github.com/fderuiter/imednet-toolkit/commit/33327cceb681eb76ce553687295a0171f40b9995))
* **datadict:** discriminate file targets in schema validation ([#1723](https://github.com/fderuiter/imednet-toolkit/issues/1723)) ([51a7dfe](https://github.com/fderuiter/imednet-toolkit/commit/51a7dfedc95b63bd10d081870eb72ff2e0f422af))
* isolate test paths and default DuckDB fixtures to in-memory mode ([#1739](https://github.com/fderuiter/imednet-toolkit/issues/1739)) ([e320d06](https://github.com/fderuiter/imednet-toolkit/commit/e320d06e9fc0684f8d4ca7e9c8c9e9611be55b69))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))
* **security:** normalize field keys in SensitivityRegistry to protect PHI ([#1722](https://github.com/fderuiter/imednet-toolkit/issues/1722)) ([741c477](https://github.com/fderuiter/imednet-toolkit/commit/741c4775c240964b6dc01bde85a9b27723f994ea))


### Performance Improvements

* **core:** memoize snake case conversions in record enrichment ([#1718](https://github.com/fderuiter/imednet-toolkit/issues/1718)) ([1364d3d](https://github.com/fderuiter/imednet-toolkit/commit/1364d3d67c0785adb8f6effb718046a53dca13ed))

## [1.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.11.0...imednet-v1.0.0) (2026-11-15)


### ⚠ BREAKING CHANGES

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Bug Fixes

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))

## [0.11.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.10.1...imednet-v0.11.0) (2026-11-15)


### Features

* **datadict:** add unified core loaders for CDISC ODM and REDCap ([#1669](https://github.com/fderuiter/imednet-toolkit/issues/1669)) ([e16658a](https://github.com/fderuiter/imednet-toolkit/commit/e16658a4f9a4b57f93ed1b2fda596464b15ec86e))
* **jobs:** implement pydantic job lifecycle state machine with monotonic transition validation ([#1674](https://github.com/fderuiter/imednet-toolkit/issues/1674)) ([a8f171e](https://github.com/fderuiter/imednet-toolkit/commit/a8f171eeb48df2108c2ad3b26716f9b4792fa047))
* query lifecycle state machine with formal discrepancy status enum ([#1673](https://github.com/fderuiter/imednet-toolkit/issues/1673)) ([9176fe3](https://github.com/fderuiter/imednet-toolkit/commit/9176fe363ba7d3425f9d6996e69b6896e0faf7ef))
* **records:** add to_dataframe export to records endpoints ([#1658](https://github.com/fderuiter/imednet-toolkit/issues/1658)) ([8390b1e](https://github.com/fderuiter/imednet-toolkit/commit/8390b1edc88e77dda3ea6e9ec8a8f2b200a938ce))
* validate deterministic status transitions in TriageStore ([#1655](https://github.com/fderuiter/imednet-toolkit/issues/1655)) ([3afdb60](https://github.com/fderuiter/imednet-toolkit/commit/3afdb60a3f13d34d793cd6b3f1661c99dca5245b))


### Bug Fixes

* **cli:** enhance central CLI dispatcher for active subparser help ([#1667](https://github.com/fderuiter/imednet-toolkit/issues/1667)) ([4bedd72](https://github.com/fderuiter/imednet-toolkit/commit/4bedd722609c1f5fbc8df5bc5966e74b5cdef0d0))
* **cli:** redirect CLI errors to standard error stream ([#1701](https://github.com/fderuiter/imednet-toolkit/issues/1701)) ([b51b8c1](https://github.com/fderuiter/imednet-toolkit/commit/b51b8c199b8b2c06f68be0e41dfac75630a8d634))
* **export:** validate SQL identifiers, directory paths, and study keys in DuckDB queries ([#1657](https://github.com/fderuiter/imednet-toolkit/issues/1657)) ([39eaa07](https://github.com/fderuiter/imednet-toolkit/commit/39eaa076b4a09e41f862f4c1b670c47c9e6888fa))
* **security:** migrate datadict XML parsing to defusedxml ([#1654](https://github.com/fderuiter/imednet-toolkit/issues/1654)) ([2c53cad](https://github.com/fderuiter/imednet-toolkit/commit/2c53cad8c0680fe0f6dd882e5748e1fdd71ff765))
* **security:** replace eval with restricted AST expression evaluation engine ([#1671](https://github.com/fderuiter/imednet-toolkit/issues/1671)) ([dccd8be](https://github.com/fderuiter/imednet-toolkit/commit/dccd8be5f64cdde01b7dc201903f1a3c611e548f))


### Performance Improvements

* **export:** prefetch variable metadata in DuckDB form export ([#1668](https://github.com/fderuiter/imednet-toolkit/issues/1668)) ([0b57cd7](https://github.com/fderuiter/imednet-toolkit/commit/0b57cd7a6a16b408f9b8fa98466ec52f43473155))


### Documentation

* align domain vocabulary across interfaces and models ([#1666](https://github.com/fderuiter/imednet-toolkit/issues/1666)) ([712409b](https://github.com/fderuiter/imednet-toolkit/commit/712409b7de232cdd710d4073bab4dd8276a77e9b))
* integrate linkcheck builder and repair broken links ([#1699](https://github.com/fderuiter/imednet-toolkit/issues/1699)) ([56d15b2](https://github.com/fderuiter/imednet-toolkit/commit/56d15b29f9e859cf66b88103ef8c8acee2804d63))

## [0.10.1](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.10.0...imednet-v0.10.1) (2026-10-23)


### Bug Fixes

* **smoke:** accept coding timestamps and preserve failure reporting ([#1623](https://github.com/fderuiter/imednet-toolkit/issues/1623)) ([6fb02dc](https://github.com/fderuiter/imednet-toolkit/commit/6fb02dc0c0bca7023076dcf6fed9b7a4bd7f3c68))

## [0.10.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.9.1...imednet-v0.10.0) (2026-09-30)


### Features

* **datadict:** standardize canonical data dictionary subsystem ([#1584](https://github.com/fderuiter/imednet-toolkit/issues/1584)) ([e7233ac](https://github.com/fderuiter/imednet-toolkit/commit/e7233aca98d6df74cb08441599ffb4c5e49cbc5c))

## [0.9.1](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.9.0...imednet-v0.9.1) (2026-09-18)


### Bug Fixes

* **ci:** reconcile accessibility workflow permissions, vpat path, and cross-environment mypy rules ([0e9b0f4](https://github.com/fderuiter/imednet-toolkit/commit/0e9b0f4c186c1714e69788141b9488fb3b489033))

## [0.9.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-v0.8.0...imednet-v0.9.0) (2026-09-10)


### Features

* Add automated dead-code prevention with Vulture ([3bbcb8c](https://github.com/fderuiter/imednet-toolkit/commit/3bbcb8c7739b27d7b890e83fd6123cb040f7ac7c))
* add live test charter with pass/skip/fail contract and update discovery/conftest/smoke semantics ([641f542](https://github.com/fderuiter/imednet-toolkit/commit/641f542c6f1d327d103a88e1a7fdbbfcef9b5132))
* cli end-to-end failure-path and output UX coverage ([811e190](https://github.com/fderuiter/imednet-toolkit/commit/811e1901453e894461d25f7688cfb0f037a57d4e))
* cli end-to-end failure-path and output UX coverage ([ce8888a](https://github.com/fderuiter/imednet-toolkit/commit/ce8888ad264946a0a7a16c1bb4a60d2675be73dc))
* **core:** implement granular entrypoint registry architecture for workflows ([da4b60d](https://github.com/fderuiter/imednet-toolkit/commit/da4b60d8568254b316284d9c89c89cf860a64f41))
* **core:** support IMEDNET_TIMEOUT and IMEDNET_STRICT_MODE settings ([49fd8bd](https://github.com/fderuiter/imednet-toolkit/commit/49fd8bd805172eef61a4e650ee1f7afe520151fb))
* decouple database sinks into unified plugins package ([47850f2](https://github.com/fderuiter/imednet-toolkit/commit/47850f20d696ea3840dcc3aaa00585a9ceef98e4))
* define live test suite contract and implement charter semantics ([642ac79](https://github.com/fderuiter/imednet-toolkit/commit/642ac79e37185a6de21472bf674f2f356d4f1531))
* enforce boundary isolation and align downstream utility logic ([dd39824](https://github.com/fderuiter/imednet-toolkit/commit/dd398240a87fa9f2e4a79e7f42febd170eed9d9d))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef8d1eb](https://github.com/fderuiter/imednet-toolkit/commit/ef8d1ebf948865d456ccd46b71b0439d5bd88b90))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef6fcea](https://github.com/fderuiter/imednet-toolkit/commit/ef6fceabd5acfa823321c54852a0dea64e61778d))
* enrich JobStatus object with auto-parsed results and metadata ([84d6083](https://github.com/fderuiter/imednet-toolkit/commit/84d6083b6f645b43bf5760da4711ea2981af93b0))
* Fully Dynamic OpenAPI Contract Resolution for automated drift validation ([#1419](https://github.com/fderuiter/imednet-toolkit/issues/1419)) ([9e1f6a7](https://github.com/fderuiter/imednet-toolkit/commit/9e1f6a7cc4f89e278628a5f46c859ddfbe10e13d))
* implement compliance-aware PHI masking for data exports ([dc19d50](https://github.com/fderuiter/imednet-toolkit/commit/dc19d503b797a3b375afd7ff6d6f35b22463b2a3))
* implement Enterprise Managed Portal with SSO and multi-tenancy ([72bd4d3](https://github.com/fderuiter/imednet-toolkit/commit/72bd4d32d7f095920551ec561821fa03229a61d3))
* implement hybrid config-driven compliance file mapping ([#1420](https://github.com/fderuiter/imednet-toolkit/issues/1420)) ([6b0e01b](https://github.com/fderuiter/imednet-toolkit/commit/6b0e01be21b32d54e5ffb6c89c4e13fe50b9a9ac))
* implement platform shared db connection, unified sink template, and UI component gallery ([ff99calf](https://github.com/fderuiter/imednet-toolkit/commit/ff99caf7ffeda68aa8bd8f8bc494b1e3cb9eb7b5))
* Implement unified API contract model for model generation ([a50e1b2](https://github.com/fderuiter/imednet-toolkit/commit/a50e1b23976489b73d251b72402e3913d9b32858))
* implement unified execution middleware and centralize pagination loop ([cb6a16e](https://github.com/fderuiter/imednet-toolkit/commit/cb6a16e05092ba59cc0768793da0608f5789cc64))
* **integrations:** implement unified functional facade for data export ([14435a6](https://github.com/fderuiter/imednet-toolkit/commit/14435a62c628972e915dfaa9b61f071b070b27b5))
* migrate legacy CSV and SQL exports to Unified Tabular Sink Engine ([786e0f2](https://github.com/fderuiter/imednet-toolkit/commit/786e0f2d552ae2f016cc4560031211240064969b))
* migrate sinks to centralized mapper with enrichment engine ([bdaeadb](https://github.com/fderuiter/imednet-toolkit/commit/bdaeadb6dce7ce48fda3dc41e775bd51c2c2416e))
* schedule daily smoke tests and standardize pipeline secrets ([#1470](https://github.com/fderuiter/imednet-toolkit/issues/1470)) ([e47dc1c](https://github.com/fderuiter/imednet-toolkit/commit/e47dc1c67631a4301a3973c77948a14f7f03b89f))
* **sdk:** dynamically synthesize unified sync/async endpoint definitions ([6ab3631](https://github.com/fderuiter/imednet-toolkit/commit/6ab3631fcef1326a3cbcbc6a013441a52bcbf2bb))
* unified verification model to eliminate log parsing in CI ([#1412](https://github.com/fderuiter/imednet-toolkit/issues/1412)) ([390423a](https://github.com/fderuiter/imednet-toolkit/commit/390423ae37d7e81df838f4c5a43ee6aeec77b259))
* unify execution protocol for list operations using UniversalExecutor ([56e6ea3](https://github.com/fderuiter/imednet-toolkit/commit/56e6ea3bb97faa877c6a4f8f42be4de41e035ca6))


### Bug Fixes

* 🔒 address upstream API drift for clinical studies and dynamic models ([1dbb29d](https://github.com/fderuiter/imednet-toolkit/commit/1dbb29d5de4ab8c420d8bb56cfa349d4ad5d75f4))
* address upstream API drift for clinical studies and dynamic models ([713c59c](https://github.com/fderuiter/imednet-toolkit/commit/713c59ca9dcd099304cc1922ed1904ca633e83de))
* **airflow:** add missing type annotation for job in sensors.py ([0650818](https://github.com/fderuiter/imednet-toolkit/commit/06508181cfebcdd3b6b610fb3de68badb41370f9))
* avoid importing streamlit app during CLI setup ([f7a51bd](https://github.com/fderuiter/imednet-toolkit/commit/f7a51bd0a2bfccf85d39a3c155df77461db1b50b))
* Avoid importing the Streamlit dashboard during CLI initialization ([a521e7b](https://github.com/fderuiter/imednet-toolkit/commit/a521e7b27995669c9f6364f5a7b4fb63197c35fd))
* broaden site/subject eligibility in discovery and add diagnostics ([af17fae](https://github.com/fderuiter/imednet-toolkit/commit/af17fae43251f69ad81812b6705177f72195ecb3))
* broaden site/subject eligibility in discovery and add diagnostics ([1a4e590](https://github.com/fderuiter/imednet-toolkit/commit/1a4e5902ff5e4eabb512b63829c0e4884ebe0ab3))
* bypass respx_mock guard in live test suite via path-based detection ([73d85de](https://github.com/fderuiter/imednet-toolkit/commit/73d85de20125d15e948151a15b4d2900bf1b00db))
* **cli:** add fallback commands for uninstalled plugins ([55b3e73](https://github.com/fderuiter/imednet-toolkit/commit/55b3e73f1a45af17ddfec52fd95c207cc224fdda))
* **core:** resolve linting, formatting, and typing CI failures ([2a8bd0f](https://github.com/fderuiter/imednet-toolkit/commit/2a8bd0f79d38650796981a1fb7d8a6b14f844b7a))
* **core:** resolve ruff formatting error in users model ([d2355ff](https://github.com/fderuiter/imednet-toolkit/commit/d2355ffa621739ed3b8f038b652601f32ac6fd83))
* **core:** resolve ruff formatting issues in paginator.py ([0646aa8](https://github.com/fderuiter/imednet-toolkit/commit/0646aa8ba44362aba3d9fe32a6affe6b6435a219))
* **core:** resolve ruff formatting issues in sdk_convenience.py ([0affad9](https://github.com/fderuiter/imednet-toolkit/commit/0affad92da8fa9a75324753b285db5f7c55318fe))
* **docs:** remove DataFrame from __all__ to fix Sphinx autodoc error ([dc3622b](https://github.com/fderuiter/imednet-toolkit/commit/dc3622bfeaf516e006bdb622a6e0c5a07541aae4))
* **docs:** resolve sphinx autodoc errors with pandas.DataFrame and fix RET503 ([4b4bb0c](https://github.com/fderuiter/imednet-toolkit/commit/4b4bb0cff42e8996af44879e6ad4ca316d43a620))
* **export:** synchronize registry operations with re-entrant lock ([400f28a](https://github.com/fderuiter/imednet-toolkit/commit/400f28ad2e47e1348d6ee90b6f0bce304775fac4))
* handle empty strings in parse_bool to resolve API drift ([159e550](https://github.com/fderuiter/imednet-toolkit/commit/159e55073f0f6c94e3311f30164e30712ffc8784))
* monorepo F401 and F841 automated cleanup ([049ce38](https://github.com/fderuiter/imednet-toolkit/commit/049ce38e492c29dc6f4d4dfd64fdc7476cb89914))
* reconcile cross-platform dependencies, linter rules, and verification gates ([91ccda7](https://github.com/fderuiter/imednet-toolkit/commit/91ccda7f6b87ce9ed555c19d9099a5de044b7ab9))
* remove stale strict mypy ignores ([3a1bd21](https://github.com/fderuiter/imednet-toolkit/commit/3a1bd21ca07f5dcf47ec6e39ecaef9e6f1446e8c))
* remove subjectKey from RegisterSubjectRequest to fix subject registration ([a5d8b34](https://github.com/fderuiter/imednet-toolkit/commit/a5d8b34cf58ba784687071dea07c7012e6ed5003))
* remove unreachable RuntimeError statement in HTTP executor ([63debf4](https://github.com/fderuiter/imednet-toolkit/commit/63debf4bffc0de6667b91603e522de489b27b115))
* resolve core mypy and formatting issues and fix obsolete test failures ([1e792f3](https://github.com/fderuiter/imednet-toolkit/commit/1e792f3b784c1f270a71799eb60e2a62c6e02d97))
* resolve iterator regressions in CLI and workflows ([be6c52c](https://github.com/fderuiter/imednet-toolkit/commit/be6c52c49fed2663f20c45df03e79994bb30bd60))
* resolve mypy type-checking errors in core package ([2172480](https://github.com/fderuiter/imednet-toolkit/commit/2172480facbe4781b9d5469da3c2486152959c0e))
* resolve NoneType AttributeErrors in live integration tests ([db27fbd](https://github.com/fderuiter/imednet-toolkit/commit/db27fbddfd05406ac61d8737694e2a17fcd37b2b))
* resolve Postman schema path dynamically for ModelEngine ([a4f188f](https://github.com/fderuiter/imednet-toolkit/commit/a4f188f65518574846cf64a734009fa223cc8f01))
* resolve ruff formatting issues in `packages/core` ([5273e46](https://github.com/fderuiter/imednet-toolkit/commit/5273e46b567c8f3ca66d3ae1597f82dcd2aee890))
* resolve ruff formatting, missing docstrings, and pin numpy to fix mypy failures in CI ([9166e51](https://github.com/fderuiter/imednet-toolkit/commit/9166e51751898090949849c2dae56a6e78b623f9))
* satisfy dashboard mypy narrowing ([e1cebc6](https://github.com/fderuiter/imednet-toolkit/commit/e1cebc6a7dc84dac2e0b02b0c75b82e159d8281c))
* suppress semgrep warning for whitelisted dynamic import ([3b34a3e](https://github.com/fderuiter/imednet-toolkit/commit/3b34a3e4e09845e9d6df83ed334ae930c2b2fe65))
* update discovery logic to handle API drift in smoke tests ([48d3c1f](https://github.com/fderuiter/imednet-toolkit/commit/48d3c1fea7a4bad79c983ea72e9cd38394fd0f74))
* use case-insensitive equality for status checks in discovery (not substring) ([d3b352d](https://github.com/fderuiter/imednet-toolkit/commit/d3b352d416724656e3f2b44bd30b0f253bd7bad8))


### Documentation

* 🖊️ Scribe: Comprehensive update of docstring placeholders ([4e13f4b](https://github.com/fderuiter/imednet-toolkit/commit/4e13f4b28b6343e1eb402c255081f24e2212d491))
* 🖊️ Scribe: Comprehensive update of docstring placeholders and fix CI ([ef5e6dd](https://github.com/fderuiter/imednet-toolkit/commit/ef5e6dd59e073e1a4996f38a4382ff1482ab9e13))
* 🖊️ Scribe: fix placeholder docstrings in core endpoints and models ([f7465da](https://github.com/fderuiter/imednet-toolkit/commit/f7465da64dcf6e0a1cebf4659e1947353603b2d8))
* 🖊️ Scribe: fix todo docstrings in core package ([4af4f68](https://github.com/fderuiter/imednet-toolkit/commit/4af4f68384e403ab1723152be7f26e396a6dea5e))
* 🖊️ Scribe: replace placeholder docstrings with comprehensive documentation ([f89cae5](https://github.com/fderuiter/imednet-toolkit/commit/f89cae5458da75bf23382afa06024bf37305bd4f))
* enforce strict docstring governance and fix sphinx warnings ([34ae046](https://github.com/fderuiter/imednet-toolkit/commit/34ae046911e03b978eb5c237508d5241bd4ab3d8))
* fix documentation build errors and native callouts ([#1432](https://github.com/fderuiter/imednet-toolkit/issues/1432)) ([77238da](https://github.com/fderuiter/imednet-toolkit/commit/77238da2a888f7419dc6d468c5e0cdc5988c2429))
* Update CLI documentation to use sphinx-argparse instead of sphinx-click ([9b400c9](https://github.com/fderuiter/imednet-toolkit/commit/9b400c98f2253c09d814d045393e4a89a7326094))

## [0.8.0](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-v0.7.0...imednet-v0.8.0) (2026-05-27)


### Features

* add atomic staged parquet partition writes ([01276aa](https://github.com/fderuiter/imednet-python-sdk/commit/01276aa3afe8a5e980d86c0c3e4e175167b54f09))
* add pyarrow dataset partitioned parquet engine ([4c8a630](https://github.com/fderuiter/imednet-python-sdk/commit/4c8a630ffbcd9d71e369239346e7488b83d2234a))
* add standards profiles and readiness validation ([33356c7](https://github.com/fderuiter/imednet-python-sdk/commit/33356c713b57d4a3091bc093eb14c4f16681fee5))
* add triage schemas, store, and review workbench scaffolding ([45d937b](https://github.com/fderuiter/imednet-python-sdk/commit/45d937b35d340d7ff38d6514fa8eec282e64ef1b))
* **cli:** add `imednet export duckdb` subcommand with filter passthrough and dependency guard ([#1028](https://github.com/fderuiter/imednet-python-sdk/issues/1028)) ([1fee464](https://github.com/fderuiter/imednet-python-sdk/commit/1fee464a9379809056d585c202328919d107fb8d))
* **cli:** register `imednet dashboard` with optional-plugin fallback and launcher ([#1030](https://github.com/fderuiter/imednet-python-sdk/issues/1030)) ([2d868f3](https://github.com/fderuiter/imednet-python-sdk/commit/2d868f38111deb90bd3ada0b95abbcee16cc06fb))
* **core:** add arrow table serialization utility ([73d8cfe](https://github.com/fderuiter/imednet-python-sdk/commit/73d8cfe25d66202b17739a3928a44fbc39adc519))
* **core:** add duckdb and other export dependencies as optional extras ([e2fc72b](https://github.com/fderuiter/imednet-python-sdk/commit/e2fc72ba8d16d19d7c509074916c4b63c4f92eb6))
* **core:** add export helpers and CLI commands for mongodb neo4j and snowflake ([018f880](https://github.com/fderuiter/imednet-python-sdk/commit/018f88087f4cd79afca08f6dba1ca37dbfcfdaab))
* **core:** add Hive-partitioned Parquet export helpers for concurrent analytical extraction ([#1023](https://github.com/fderuiter/imednet-python-sdk/issues/1023)) ([09cf8e5](https://github.com/fderuiter/imednet-python-sdk/commit/09cf8e5416bc6042a56802be801e2ffe2535d0a1))
* **core:** add native DuckDB export APIs for full-study and per-form integrations ([#1024](https://github.com/fderuiter/imednet-python-sdk/issues/1024)) ([3c2c5da](https://github.com/fderuiter/imednet-python-sdk/commit/3c2c5daf4656a1ff7729130e38115dc4684e98bf))
* **core:** enrich mongodb export envelopes with canonical metadata ([2b740bd](https://github.com/fderuiter/imednet-python-sdk/commit/2b740bd1e17e4073606f76b9daf87440ec984ab6))
* **core:** export MultiStudyOrchestrator and orchestration types from top-level `imednet` API ([#1043](https://github.com/fderuiter/imednet-python-sdk/issues/1043)) ([e142a0e](https://github.com/fderuiter/imednet-python-sdk/commit/e142a0e4a112b469553ab832676e7f8c9cbd3732))
* **core:** export sink architecture for Neo4j, MongoDB, and Snowflake ([#1109](https://github.com/fderuiter/imednet-python-sdk/issues/1109)) ([919a004](https://github.com/fderuiter/imednet-python-sdk/commit/919a004e7503dfdc31b226f43f6a6771a4f74830))
* **core:** harden parquet commit failure cleanup ([776c4bf](https://github.com/fderuiter/imednet-python-sdk/commit/776c4bf2417bbce09212ab3420210376d957c948))
* **errors:** introduce orchestration-specific error types in `imednet.errors` ([#1035](https://github.com/fderuiter/imednet-python-sdk/issues/1035)) ([158e483](https://github.com/fderuiter/imednet-python-sdk/commit/158e483f600a4cb2ef11910bbd8aa0ce807c88b5))
* finalize pyarrow partitioned storage engine integration ([e2e661d](https://github.com/fderuiter/imednet-python-sdk/commit/e2e661d0875310bd39d3d0842ac03190c092cece))
* **models:** add study configuration schemas for reporting ([b2098f3](https://github.com/fderuiter/imednet-python-sdk/commit/b2098f380fd8511a25f7136a54dc4e53d5656bd2))
* **orchestration:** add `studyKey` log context alias to multi-study worker telemetry ([#1073](https://github.com/fderuiter/imednet-python-sdk/issues/1073)) ([9a652b9](https://github.com/fderuiter/imednet-python-sdk/commit/9a652b9fedfacabe54a0e5b0d68448c3cc6ea1b2))
* **orchestration:** add concurrent `execute_pipeline` with per-study isolation and normalized results ([#1038](https://github.com/fderuiter/imednet-python-sdk/issues/1038)) ([d1a6b3f](https://github.com/fderuiter/imednet-python-sdk/commit/d1a6b3f47569b8b962a5d698f9a9517e79457f07))
* **orchestration:** add StudyContextLogAdapter for per-study log enrichment ([#1036](https://github.com/fderuiter/imednet-python-sdk/issues/1036)) ([9d27585](https://github.com/fderuiter/imednet-python-sdk/commit/9d275859e0ea4e4ed74eaf85d463e25b978d1bc7))
* **orchestration:** add typed worker protocol and normalized result schema for orchestrator contracts ([#1031](https://github.com/fderuiter/imednet-python-sdk/issues/1031)) ([fd7cdde](https://github.com/fderuiter/imednet-python-sdk/commit/fd7cddeb0b3f1f60a7e7a71ec1dfe233f12538f1))
* **orchestration:** implement MultiStudyOrchestrator initialization and active-study filter resolution ([#1037](https://github.com/fderuiter/imednet-python-sdk/issues/1037)) ([b7d4660](https://github.com/fderuiter/imednet-python-sdk/commit/b7d46606c146933788e30d7f1dec58a05dcccb80))
* **orchestration:** propagate study_context() into ThreadPoolExecutor worker threads ([#1041](https://github.com/fderuiter/imednet-python-sdk/issues/1041)) ([d1df7be](https://github.com/fderuiter/imednet-python-sdk/commit/d1df7be70d17c40638770debdab7d9bf478c8887))
* **orchestration:** scaffold `imednet.orchestration` package namespace and public surface ([#1026](https://github.com/fderuiter/imednet-python-sdk/issues/1026)) ([73bdd32](https://github.com/fderuiter/imednet-python-sdk/commit/73bdd321f57d540443381445dbdd08824a15610b))
* **performance:** add sync worker, chunked workflows, and paginated guardrails ([fb76e71](https://github.com/fderuiter/imednet-python-sdk/commit/fb76e71fa2851dda11e8910b55533abe99291616))
* stream chunked workflow exports ([2feacec](https://github.com/fderuiter/imednet-python-sdk/commit/2feacec8f4921e6fefb9bb70051293686413897d))
* validate reporting profile names ([14422c3](https://github.com/fderuiter/imednet-python-sdk/commit/14422c343b3c8349fdea370d24329ee1d323bd92))


### Bug Fixes

* align snowflake import guidance ([20ecd6a](https://github.com/fderuiter/imednet-python-sdk/commit/20ecd6ae2ef6e1c6aed6c2a9509366b9644173ab))
* **analytics:** exercise DuckDB and Hive-Parquet paths in the default CI/dev environment ([#1034](https://github.com/fderuiter/imednet-python-sdk/issues/1034)) ([17c7fa8](https://github.com/fderuiter/imednet-python-sdk/commit/17c7fa8b7d279105a8336c00b2dc1f666b47a18a))
* **core:** address export CLI and sink review follow-ups ([4ac2d95](https://github.com/fderuiter/imednet-python-sdk/commit/4ac2d958326b2f9f6f4920e5c902ed1941bed7b1))
* **parquet:** enable union-by-name hive parquet query ([829cf66](https://github.com/fderuiter/imednet-python-sdk/commit/829cf66b0b29c17cda60535e706538f7a9fe7484))
* validate hive partition keys before writing parquet ([1e1d2a5](https://github.com/fderuiter/imednet-python-sdk/commit/1e1d2a54ff05021add48768acb43b1766b80d801))


### Documentation

* clarify chunked workflow streaming APIs ([fe70965](https://github.com/fderuiter/imednet-python-sdk/commit/fe709657f08a62942e20ba1d05b3b08935418f84))
* **orchestration:** Sphinx API reference, module docstrings, and multi-study pipeline example ([#1047](https://github.com/fderuiter/imednet-python-sdk/issues/1047)) ([b3a61de](https://github.com/fderuiter/imednet-python-sdk/commit/b3a61dee38a34b1cff4fbc70059fdf9c9f0c3c1b))

## [0.7.0](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-v0.6.2...imednet-v0.7.0) (2026-05-21)


### Features

* **plugins:** add PluginProtocol, PluginLoadError, plugin authoring docs and tests ([19a977b](https://github.com/fderuiter/imednet-python-sdk/commit/19a977b825ba80e0d5f418ce4a143c687782083f))


### Bug Fixes

* fully suppress httpx/httpcore logs during request execution ([d8f264e](https://github.com/fderuiter/imednet-python-sdk/commit/d8f264ed00b55c7c77abb2b0e26c40b74bd7d130))
* harden credential redaction in auth, errors, transport, and CLI tests ([fddefc0](https://github.com/fderuiter/imednet-python-sdk/commit/fddefc0401ba17967abcc4f7b46c3f90555f9bfa))
* **http:** normalize encoded path segments safely ([e6e7489](https://github.com/fderuiter/imednet-python-sdk/commit/e6e748951ec60f1c4d349ed6bc7a00035d040767))
* improve redaction matching and simplify log suppression ([000c46f](https://github.com/fderuiter/imednet-python-sdk/commit/000c46fd2cef1ce54d8173e8769e937a6af93be5))
* **plugins:** remove redundant pass in PluginLoadError body ([d3f20e9](https://github.com/fderuiter/imednet-python-sdk/commit/d3f20e91649b73572abb699464f612996c71fb7c))
* refine paginator cursor state semantics ([8d205e7](https://github.com/fderuiter/imednet-python-sdk/commit/8d205e7ebd8f69c032249d475a6e38c39fbb2fce))
* tighten paginator cursor validation message formatting ([257a1b6](https://github.com/fderuiter/imednet-python-sdk/commit/257a1b6d741a6e0b60a689a7b20116039fc4e54a))


### Documentation

* ✍️ Scribe: fix broken optional dependency installation commands ([20ae098](https://github.com/fderuiter/imednet-python-sdk/commit/20ae09880daf9ca7430f34d5a3a9baa70071ef6d))

## [0.6.2](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-v0.6.1...imednet-v0.6.2) (2026-05-19)


### Bug Fixes

* remove stateful instance caching from endpoints for thread-safety ([1b8acb4](https://github.com/fderuiter/imednet-python-sdk/commit/1b8acb4e0244090f3034dc3d8057f191d1d0cdb4))

## [0.6.1](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-v0.6.0...imednet-v0.6.1) (2026-05-13)


### Bug Fixes

* resolve workspace package build metadata ([9f3be6c](https://github.com/fderuiter/imednet-python-sdk/commit/9f3be6c642944a09cdb151152ec8d6788dd34d3b))
* stabilize workspace dependency validation ([9b7799f](https://github.com/fderuiter/imednet-python-sdk/commit/9b7799f8c138b009cf92bed97f031bd5d29615da))
* use package-local core readme for builds ([d672c5f](https://github.com/fderuiter/imednet-python-sdk/commit/d672c5fe6afd85a04ffa0b8814115685778c5e92))
