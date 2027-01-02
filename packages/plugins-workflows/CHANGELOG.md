# Changelog

## [2.3.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v2.2.0...imednet-workflows-v2.3.0) (2027-01-02)


### Features

* **deps:** support pandas 3, DuckDB 2, PyArrow 26 and HTTPX 0.29 ([#2560](https://github.com/fderuiter/imednet-toolkit/issues/2560)) ([d7200c1](https://github.com/fderuiter/imednet-toolkit/commit/d7200c10d665411beec39b3a40579f9609652985))
* **veeva:** add profile-scoped Veeva credential store and auth CLI ([#2593](https://github.com/fderuiter/imednet-toolkit/issues/2593)) ([cc224e3](https://github.com/fderuiter/imednet-toolkit/commit/cc224e32b0f668092f1b44af96de901bd636b6aa))
* **workflows:** add experimental Veeva Vault connector ([#2541](https://github.com/fderuiter/imednet-toolkit/issues/2541)) ([17b6c37](https://github.com/fderuiter/imednet-toolkit/commit/17b6c37fa321a582bc116faa7721d82a41e689b4))
* **workflows:** inspect a Vault's setup and match it to a Study ([#2572](https://github.com/fderuiter/imednet-toolkit/issues/2572)) ([7f5a5da](https://github.com/fderuiter/imednet-toolkit/commit/7f5a5dad18acca63052111eef17193d6d1637048))


### Bug Fixes

* **cli:** bind active profile in CLI dispatch and workflow store paths ([#2540](https://github.com/fderuiter/imednet-toolkit/issues/2540)) ([ad4c8a1](https://github.com/fderuiter/imednet-toolkit/commit/ad4c8a17a8c2a92f9e57bd4804685d938d21ac24))
* **security:** enforce workspace security-floor parity in published manifests ([#2582](https://github.com/fderuiter/imednet-toolkit/issues/2582)) ([de438e9](https://github.com/fderuiter/imednet-toolkit/commit/de438e979a6dad29099370df058d1d707af9178c))
* **workflows:** include configured Visit object in export_vault ([#2600](https://github.com/fderuiter/imednet-toolkit/issues/2600)) ([cba9708](https://github.com/fderuiter/imednet-toolkit/commit/cba970826ed0880e2012b474512f97ee87a2c28b))
* **workflows:** remove --profile alias from validate-standards ([#2511](https://github.com/fderuiter/imednet-toolkit/issues/2511)) ([85ec9d6](https://github.com/fderuiter/imednet-toolkit/commit/85ec9d66f4eb212c843feb811c593b2aea0cd867))


### Performance Improvements

* **subjects:** run filtered subject preflight concurrently with site validation ([#2596](https://github.com/fderuiter/imednet-toolkit/issues/2596)) ([de7a4e9](https://github.com/fderuiter/imednet-toolkit/commit/de7a4e97ac916f7ec3d62d6b16c3b8a62e76f495))
* **workflows:** filter, parallelize, and index UAT correlation lookups ([#2602](https://github.com/fderuiter/imednet-toolkit/issues/2602)) ([4657e30](https://github.com/fderuiter/imednet-toolkit/commit/4657e30c9fd2eb065d0b8a0afd10f253b5d8e8a9))
* **workflows:** load subjects and records lazily in async UAT correlation ([#2578](https://github.com/fderuiter/imednet-toolkit/issues/2578)) ([f3a9173](https://github.com/fderuiter/imednet-toolkit/commit/f3a91738900913508771c622d1eddb63cfbb42bf))
* **workflows:** parallelize Veeva fetches and reuse metadata caches ([#2601](https://github.com/fderuiter/imednet-toolkit/issues/2601)) ([5faa564](https://github.com/fderuiter/imednet-toolkit/commit/5faa5642d1b4d1c0b3804ac5518e2ed15a5707f4))
* **workflows:** short-circuit unprefixed lookups and single-dump lazy payloads ([#2599](https://github.com/fderuiter/imednet-toolkit/issues/2599)) ([c344010](https://github.com/fderuiter/imednet-toolkit/commit/c34401074a5a1100087114039287425e9414c062))

## [2.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v2.1.0...imednet-workflows-v2.2.0) (2026-12-19)


### Features

* add StudyTarget and profile directory isolation ([#2411](https://github.com/fderuiter/imednet-toolkit/issues/2411)) ([c1ac701](https://github.com/fderuiter/imednet-toolkit/commit/c1ac7010818b70d73f4d0d4c2829aa95a2980c69))
* isolate default audit lakehouse path and allow :memory: runs ([#2403](https://github.com/fderuiter/imednet-toolkit/issues/2403)) ([0f38822](https://github.com/fderuiter/imednet-toolkit/commit/0f388220b973b48e1726b09c3fb7eafb7da1935e))
* validate SDTM domains and emit stderr export summaries ([#2409](https://github.com/fderuiter/imednet-toolkit/issues/2409)) ([0ee858a](https://github.com/fderuiter/imednet-toolkit/commit/0ee858a2c97ce4c7f2a3035b987cb1d207554137))
* **workflows:** add async criteria streaming and unify criteria pipeline ([#2452](https://github.com/fderuiter/imednet-toolkit/issues/2452)) ([816c444](https://github.com/fderuiter/imednet-toolkit/commit/816c444e8858e63eb17a430533afc352a2e605bf))
* **workflows:** add dedicated 0600 local key-ring with MultiFernet rotation ([#2410](https://github.com/fderuiter/imednet-toolkit/issues/2410)) ([6fdea73](https://github.com/fderuiter/imednet-toolkit/commit/6fdea73d41c313c8e8a058300885e3b1626151cf))


### Bug Fixes

* **deps:** pin cryptography lower bound and guard external dependency specifiers ([#2428](https://github.com/fderuiter/imednet-toolkit/issues/2428)) ([3913eaf](https://github.com/fderuiter/imednet-toolkit/commit/3913eaf9865a29cd48fbef9de206017156e75885))
* **workflows:** pass variable labels for query ODM annotation PHI masking ([#2424](https://github.com/fderuiter/imednet-toolkit/issues/2424)) ([b474fad](https://github.com/fderuiter/imednet-toolkit/commit/b474fadafe9874f87867ab92e0f1f5953c4bdbc4))
* **workflows:** propagate sdk.profile via SPI and shared store path helpers ([#2447](https://github.com/fderuiter/imednet-toolkit/issues/2447)) ([97c0032](https://github.com/fderuiter/imednet-toolkit/commit/97c00325aaf0558b545e2f7f40d069a02b84ba36))

## [2.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v2.0.0...imednet-workflows-v2.1.0) (2026-12-14)


### Features

* **sdtm:** unify label-aware PHI normalization SPI contract ([#2362](https://github.com/fderuiter/imednet-toolkit/issues/2362)) ([e180c35](https://github.com/fderuiter/imednet-toolkit/commit/e180c357bcc3fa67df4b60817dc55026b3bb3fe2))


### Bug Fixes

* default wrapper resolve_results to None and wire policy in pollers ([#2386](https://github.com/fderuiter/imednet-toolkit/issues/2386)) ([e259b02](https://github.com/fderuiter/imednet-toolkit/commit/e259b02de82792a6dafba32cf319f40eba98300c))
* **export:** use canonical facade methods in async tabular exporters ([#2353](https://github.com/fderuiter/imednet-toolkit/issues/2353)) ([83e545c](https://github.com/fderuiter/imednet-toolkit/commit/83e545c1af94ff142dafb009619858db44eeadd1))
* **lint:** re-enable masked Ruff bug and security rules ([#2378](https://github.com/fderuiter/imednet-toolkit/issues/2378)) ([d4fe60a](https://github.com/fderuiter/imednet-toolkit/commit/d4fe60a38de5c46f2314ff994b77cd64e28b31e3))
* **phi:** unify label-aware PHI masking through shared SPI helper ([#2381](https://github.com/fderuiter/imednet-toolkit/issues/2381)) ([f8af231](https://github.com/fderuiter/imednet-toolkit/commit/f8af231a61b8317eda6a88ec916efabf1a928344))


### Performance Improvements

* **workflows:** optimize CachedRecordsLoader initial sync, preflight, and chunked upserts ([#2363](https://github.com/fderuiter/imednet-toolkit/issues/2363)) ([d80a4ba](https://github.com/fderuiter/imednet-toolkit/commit/d80a4bacf877bbffc284b61ed4a20933d67959af))

## [2.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v1.2.0...imednet-workflows-v2.0.0) (2026-12-13)


### ⚠ BREAKING CHANGES

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Features

* add symmetric CSV upsert and schema-aware CLI dry-run ([#2026](https://github.com/fderuiter/imednet-toolkit/issues/2026)) ([c8bb983](https://github.com/fderuiter/imednet-toolkit/commit/c8bb983c0cee63ecaf5e9f2202c712491a0dd351))
* add tabular record import and CLI write commands ([#1978](https://github.com/fderuiter/imednet-toolkit/issues/1978)) ([358fbb9](https://github.com/fderuiter/imednet-toolkit/commit/358fbb9191035135056cd9513bdeaa281cb4ffe0))
* **airflow:** align Airflow 3 provider UI metadata, template fields, and SQL exports ([#1999](https://github.com/fderuiter/imednet-toolkit/issues/1999)) ([fb5b4c0](https://github.com/fderuiter/imednet-toolkit/commit/fb5b4c0dcf68200855f79f00e0bf75ef07e3eb65))
* **audit:** add bounded revision filters, chain checks, CLI exports, and DuckDB diffs ([#2145](https://github.com/fderuiter/imednet-toolkit/issues/2145)) ([502dd02](https://github.com/fderuiter/imednet-toolkit/commit/502dd02cce6962620111b45667602fb489b8073f))
* centralize batch coordination and job error diagnostics ([#1909](https://github.com/fderuiter/imednet-toolkit/issues/1909)) ([20232c6](https://github.com/fderuiter/imednet-toolkit/commit/20232c6729f185cf7941cf9585ba1bd9ec089dcb))
* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* **cli:** add modal key routing, shortcut overlay, and structured subject-data views ([#2249](https://github.com/fderuiter/imednet-toolkit/issues/2249)) ([6dd2116](https://github.com/fderuiter/imednet-toolkit/commit/6dd2116834e282cd2fdb7786e882a12756c4e7e0))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* **cli:** implement live ANSI terminal progress rendering with poller integration ([#1852](https://github.com/fderuiter/imednet-toolkit/issues/1852)) ([9ea62ef](https://github.com/fderuiter/imednet-toolkit/commit/9ea62ef13339f034e983d8af5b7ba1e1b2048408))
* **cli:** unify PHI masking, grid views, and record pagination via SPI ([#2201](https://github.com/fderuiter/imednet-toolkit/issues/2201)) ([fee7e26](https://github.com/fderuiter/imednet-toolkit/commit/fee7e269b8bd39c8b7e5b7ee88b86dfb3475505e))
* **core:** compile endpoint queries with strict schema validation ([#2227](https://github.com/fderuiter/imednet-toolkit/issues/2227)) ([25fa427](https://github.com/fderuiter/imednet-toolkit/commit/25fa42701cddbc3ab90fd52d5223b30a574dfddf))
* curate async autocomplete, enforce deprecation gates, and unify export guides ([#2253](https://github.com/fderuiter/imednet-toolkit/issues/2253)) ([baf5507](https://github.com/fderuiter/imednet-toolkit/commit/baf550788bb649020d99021b50fffcb2290cfbda))
* **datadict:** extend DataDictionary and OdmArchive for lossless rule exchange ([#2237](https://github.com/fderuiter/imednet-toolkit/issues/2237)) ([6a0d855](https://github.com/fderuiter/imednet-toolkit/commit/6a0d855700a96ecc9b730375adef86ec99e242fc))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* embed lifecycle invariants in domain models and stores ([#1915](https://github.com/fderuiter/imednet-toolkit/issues/1915)) ([2154ff4](https://github.com/fderuiter/imednet-toolkit/commit/2154ff4479fcee63d70d55407694af3e1d7e3ab9))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* expand record request subclasses and resolve batch results ([#2207](https://github.com/fderuiter/imednet-toolkit/issues/2207)) ([c394741](https://github.com/fderuiter/imednet-toolkit/commit/c39474192e3a03f462718d5a91f330953d9ad5ea))
* filter queries by status and add workflow triage CLI ([#2221](https://github.com/fderuiter/imednet-toolkit/issues/2221)) ([e9ac2a0](https://github.com/fderuiter/imednet-toolkit/commit/e9ac2a0f1dca538d789d8b6a16d8129508648867))
* gate study readiness via bounded pre-write spool ([#2229](https://github.com/fderuiter/imednet-toolkit/issues/2229)) ([eb956cd](https://github.com/fderuiter/imednet-toolkit/commit/eb956cd270089577b0cb6407c1fee682a6f1069f))
* integrate typed job polling and CLI JSON contracts ([#1750](https://github.com/fderuiter/imednet-toolkit/issues/1750)) ([72e8957](https://github.com/fderuiter/imednet-toolkit/commit/72e8957959159467c22875757526ac0d232e5a38))
* introduce unified batch outcome model and verification policy ([#2348](https://github.com/fderuiter/imednet-toolkit/issues/2348)) ([021e5af](https://github.com/fderuiter/imednet-toolkit/commit/021e5afb91bd0e0f1e0315345c78a304d2513557))
* merge tabular records with Snowflake schema evolution ([a596cc1](https://github.com/fderuiter/imednet-toolkit/commit/a596cc154cc426f5c3c51139139b281e0951c1ca))
* native CDISC ODM XML serialization and SDTM domain mapper ([#1745](https://github.com/fderuiter/imednet-toolkit/issues/1745)) ([426723d](https://github.com/fderuiter/imednet-toolkit/commit/426723d8bb1b5c95843fb81960ad3ccdafc95147))
* query lifecycle state machine with formal discrepancy status enum ([#1673](https://github.com/fderuiter/imednet-toolkit/issues/1673)) ([9176fe3](https://github.com/fderuiter/imednet-toolkit/commit/9176fe363ba7d3425f9d6996e69b6896e0faf7ef))
* **records:** normalize and expand BaseRecordRequest models across record writes ([#2200](https://github.com/fderuiter/imednet-toolkit/issues/2200)) ([1fd6f3c](https://github.com/fderuiter/imednet-toolkit/commit/1fd6f3c220aab007f71ba6d4b7c073f530af2e23))
* **standards:** implement CDASH and SDTM deterministic normalization engine ([#1744](https://github.com/fderuiter/imednet-toolkit/issues/1744)) ([c1ba240](https://github.com/fderuiter/imednet-toolkit/commit/c1ba240565c08f7fb04563fc95b896e729990018))
* **uat:** implement in-engine state machine and monotonic job updates ([#1715](https://github.com/fderuiter/imednet-toolkit/issues/1715)) ([78855ab](https://github.com/fderuiter/imednet-toolkit/commit/78855abd570e2da4c40b9bb96be63e148a215a40))
* unify async-first core engine and native async database sinks ([#2190](https://github.com/fderuiter/imednet-toolkit/issues/2190)) ([906c493](https://github.com/fderuiter/imednet-toolkit/commit/906c493a9f840a21690f5b6149541e675b8a4bf0))
* unify CDISC ODM 1.3.2 and Dataset-JSON v1.1 exchange ([#2188](https://github.com/fderuiter/imednet-toolkit/issues/2188)) ([06fc815](https://github.com/fderuiter/imednet-toolkit/commit/06fc815163d5f5c8e56c439297b3d4ad437903ef))
* unify DataDictionary validation with XML rule evaluator ([#1913](https://github.com/fderuiter/imednet-toolkit/issues/1913)) ([2595f8e](https://github.com/fderuiter/imednet-toolkit/commit/2595f8e43ccf70f03dbe94ae3200143cdbfefb19))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))
* validate deterministic status transitions in TriageStore ([#1655](https://github.com/fderuiter/imednet-toolkit/issues/1655)) ([3afdb60](https://github.com/fderuiter/imednet-toolkit/commit/3afdb60a3f13d34d793cd6b3f1661c99dca5245b))
* **validation:** enforce structured hard-error blocking in quality gate ([#2332](https://github.com/fderuiter/imednet-toolkit/issues/2332)) ([2bd069e](https://github.com/fderuiter/imednet-toolkit/commit/2bd069eb6cbb499302406e2d8aa95ffbad6c9692))
* **workflows:** add interactive console wizards and parameter validation ([#1843](https://github.com/fderuiter/imednet-toolkit/issues/1843)) ([c78001a](https://github.com/fderuiter/imednet-toolkit/commit/c78001afa5bd8f120fbe8605fab2d01c7f60f915))
* **workflows:** add SQLite sync epoch state machine and SyncWorker lifecycle ([#1959](https://github.com/fderuiter/imednet-toolkit/issues/1959)) ([f1b42b8](https://github.com/fderuiter/imednet-toolkit/commit/f1b42b8f6e6b8dc374fe7e9d5057e803b65e2b6a))
* **workflows:** add vital signs (VS) SDTM domain specification ([#1796](https://github.com/fderuiter/imednet-toolkit/issues/1796)) ([8e5389c](https://github.com/fderuiter/imednet-toolkit/commit/8e5389c8758ba7378e2446abaf8bf2333d2a8192))
* **workflows:** bridge QueryManagementWorkflow to TriageStore with schema v2 ([#1977](https://github.com/fderuiter/imednet-toolkit/issues/1977)) ([62e5694](https://github.com/fderuiter/imednet-toolkit/commit/62e56947ab9a78b04d0c4381479a957543b9de88))
* **workflows:** concurrent batch job polling for bulk record submission ([#1651](https://github.com/fderuiter/imednet-toolkit/issues/1651)) ([ac5411a](https://github.com/fderuiter/imednet-toolkit/commit/ac5411add039fc77a9714cf5eeec84d5a098663c))
* **workflows:** implement stream execution state machine with atomic transaction guards ([#1659](https://github.com/fderuiter/imednet-toolkit/issues/1659)) ([f379d13](https://github.com/fderuiter/imednet-toolkit/commit/f379d13eb492682ab27db12dcf9c9e59c9a8cba1))
* **workflows:** persist query context in triage store and isolate simulation stores ([#2248](https://github.com/fderuiter/imednet-toolkit/issues/2248)) ([b7b222c](https://github.com/fderuiter/imednet-toolkit/commit/b7b222c174492dc8e49b3d74927078cfffa7a183))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))
* **workflows:** register missing workflow entrypoints and add contract parity test ([#1775](https://github.com/fderuiter/imednet-toolkit/issues/1775)) ([562ca4f](https://github.com/fderuiter/imednet-toolkit/commit/562ca4f5462e18635e0438526246e71fb9c8f5dd))
* **workflows:** support optional flags in subject-data CLI ([#1820](https://github.com/fderuiter/imednet-toolkit/issues/1820)) ([62cc9c3](https://github.com/fderuiter/imednet-toolkit/commit/62cc9c39995b71e85ca3c09ba5638b24d4b4a4f4))


### Bug Fixes

* **airflow:** enforce optimistic Variable CAS and target-scoped stream names ([#2152](https://github.com/fderuiter/imednet-toolkit/issues/2152)) ([fd55407](https://github.com/fderuiter/imednet-toolkit/commit/fd55407d6543aa4a2d4dbb1d5838b24d77c43a88))
* **airflow:** repair Airflow 3 provider discovery, XCom checkpoints, and DuckDB dispatch ([#1970](https://github.com/fderuiter/imednet-toolkit/issues/1970)) ([e778b17](https://github.com/fderuiter/imednet-toolkit/commit/e778b17e91025a11e0aeb11d8eee8d558cb09700))
* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* **airflow:** use Airflow Variable checkpoints and verify Job resultUrl ([#1995](https://github.com/fderuiter/imednet-toolkit/issues/1995)) ([ce2e65c](https://github.com/fderuiter/imednet-toolkit/commit/ce2e65c14ce46ad999d80498d4f78d9d0fcbc7d2))
* align Dataset-JSON v1.1, ODM 1.3.2 snapshots, and workflow PHI masking ([#2204](https://github.com/fderuiter/imednet-toolkit/issues/2204)) ([1964276](https://github.com/fderuiter/imednet-toolkit/commit/19642769bee036a4ec42f3b02a028a26bca554f7))
* align DD deprecation via shared SPI classifier ([#2294](https://github.com/fderuiter/imednet-toolkit/issues/2294)) ([f74b1e6](https://github.com/fderuiter/imednet-toolkit/commit/f74b1e67b0fcd6f296327dcecae55abe12fa29e1))
* align filters, exports, and DuckDB revision schemas ([478f0fb](https://github.com/fderuiter/imednet-toolkit/commit/478f0fb44d34ffba811cfe816bc2865848106582))
* align package manifests, contributor docs, and drift validators ([#2038](https://github.com/fderuiter/imednet-toolkit/issues/2038)) ([d0fa6a5](https://github.com/fderuiter/imednet-toolkit/commit/d0fa6a51660645035f8f77607302c63ee8d30cd5))
* bridge deprecated workflow shims and registry async markers ([#2235](https://github.com/fderuiter/imednet-toolkit/issues/2235)) ([7e38519](https://github.com/fderuiter/imednet-toolkit/commit/7e385199ea448e1ac01531370792ee4d52e0f54f))
* **cdisc:** centralize whitelist scoping in build_odm_archive ([#2334](https://github.com/fderuiter/imednet-toolkit/issues/2334)) ([ca1700c](https://github.com/fderuiter/imednet-toolkit/commit/ca1700c72ea533829ee1caf7169cf3f8e42f6437))
* **cdisc:** enforce Dataset-JSON single-file guards, type coercion, and v1.1 validation ([#2226](https://github.com/fderuiter/imednet-toolkit/issues/2226)) ([ccbd2a0](https://github.com/fderuiter/imednet-toolkit/commit/ccbd2a030050242ca5b773aa40e76ab3bc81cce5))
* **cli,sdk:** unify SDK/CLI diagnostics and resilient wizard prompts ([#2250](https://github.com/fderuiter/imednet-toolkit/issues/2250)) ([7725fab](https://github.com/fderuiter/imednet-toolkit/commit/7725fab04b606a96fb78ae29229246e9aa0dfbd4))
* **cli:** add version flags, module entry points, leaf global flags, and clean metavars ([#2278](https://github.com/fderuiter/imednet-toolkit/issues/2278)) ([c839ee2](https://github.com/fderuiter/imednet-toolkit/commit/c839ee2657d095c7e14d5bf2b7bc3a45aea4eafa))
* **cli:** thread endpoint filter allowlists through CLI preflight ([bee7d00](https://github.com/fderuiter/imednet-toolkit/commit/bee7d00fcc205c4acfdcdd256a3d0eb2a391d859))
* **cli:** unify CLI contracts in core SPI ([#1960](https://github.com/fderuiter/imednet-toolkit/issues/1960)) ([7f0c9fa](https://github.com/fderuiter/imednet-toolkit/commit/7f0c9fa742facb4c72c5beeae2ef9adc90434d82))
* **cli:** unify CLI output and format contracts via SPI ([#1987](https://github.com/fderuiter/imednet-toolkit/issues/1987)) ([2caa9c6](https://github.com/fderuiter/imednet-toolkit/commit/2caa9c6c14a61b73739bba133fdb222e1b217b97))
* **cli:** unify record-data filters, flag aliases, and help sorting ([#2346](https://github.com/fderuiter/imednet-toolkit/issues/2346)) ([fe43088](https://github.com/fderuiter/imednet-toolkit/commit/fe4308866a5ce14261cb6e3664183e44466b4760))
* **cli:** unify terminal policy with opt-out interactive mode ([#1888](https://github.com/fderuiter/imednet-toolkit/issues/1888)) ([066801e](https://github.com/fderuiter/imednet-toolkit/commit/066801e349af5b96b543b7e261aad7b06c9d879e))
* **contracts:** purify Postman contracts and enforce upstream schemas ([#2074](https://github.com/fderuiter/imednet-toolkit/issues/2074)) ([51fa1aa](https://github.com/fderuiter/imednet-toolkit/commit/51fa1aa8a0d137528a0695a28fbe2dd5ac030e62))
* **core:** align dynamic stubs and endpoint contracts ([#1967](https://github.com/fderuiter/imednet-toolkit/issues/1967)) ([429b69c](https://github.com/fderuiter/imednet-toolkit/commit/429b69c68b23896e18962b83cea88c9d649aa56a))
* **core:** align predicates, status strings, and cached queries ([#2172](https://github.com/fderuiter/imednet-toolkit/issues/2172)) ([5230618](https://github.com/fderuiter/imednet-toolkit/commit/523061838aa8e9019e5b596da75a95939f943bcd))
* **core:** restrict evaluator method calls to safe allowlist ([#1806](https://github.com/fderuiter/imednet-toolkit/issues/1806)) ([980cb31](https://github.com/fderuiter/imednet-toolkit/commit/980cb315882a9c5df17429beb09e8524f3e339fd))
* **deps:** relax filelock constraint and upgrade vulnerable runtime packages ([#1672](https://github.com/fderuiter/imednet-toolkit/issues/1672)) ([efc39d3](https://github.com/fderuiter/imednet-toolkit/commit/efc39d3cd17d06af71268657c9b5862003fc014f))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* enforce canonical request, error, and contract boundaries ([#2225](https://github.com/fderuiter/imednet-toolkit/issues/2225)) ([962f871](https://github.com/fderuiter/imednet-toolkit/commit/962f871d2f13536adcdb37f053b0e48cd7c00ce0))
* enforce endpoint filter registries and list-only contracts ([#1893](https://github.com/fderuiter/imednet-toolkit/issues/1893)) ([ed927c0](https://github.com/fderuiter/imednet-toolkit/commit/ed927c0f67f9983cc1ba38fb0b0b5df95358ea87))
* enforce explicit triage paths, contextual validators, and shared QueryStatus ([#2234](https://github.com/fderuiter/imednet-toolkit/issues/2234)) ([c30de4c](https://github.com/fderuiter/imednet-toolkit/commit/c30de4cefcf3f5c966d8c25e0798e615fb02b3ef))
* enforce strict schemas and expand standards profiles ([#2115](https://github.com/fderuiter/imednet-toolkit/issues/2115)) ([cacdb06](https://github.com/fderuiter/imednet-toolkit/commit/cacdb0686b3e9db4f376c819b204f96b5cf4c1dd))
* evaluate pagination and limit slices after client-side filters ([#2232](https://github.com/fderuiter/imednet-toolkit/issues/2232)) ([e3e9627](https://github.com/fderuiter/imednet-toolkit/commit/e3e96275897ed9f930b5d5839447974fb096b046))
* **export:** enforce idempotent incremental syncs and retain SDTM lineage ([#2068](https://github.com/fderuiter/imednet-toolkit/issues/2068)) ([29f9857](https://github.com/fderuiter/imednet-toolkit/commit/29f9857e2b5ad022a6a3c3bd6dc2ab860a0635a8))
* **export:** reconcile incremental exports directly in destination files ([#1964](https://github.com/fderuiter/imednet-toolkit/issues/1964)) ([f8a7758](https://github.com/fderuiter/imednet-toolkit/commit/f8a775886c2c94910ac9853afc0f1266b318ac18))
* **export:** validate SQL identifiers, directory paths, and study keys in DuckDB queries ([#1657](https://github.com/fderuiter/imednet-toolkit/issues/1657)) ([39eaa07](https://github.com/fderuiter/imednet-toolkit/commit/39eaa076b4a09e41f862f4c1b670c47c9e6888fa))
* hydrate schema caches from forms and align contracts ([#2223](https://github.com/fderuiter/imednet-toolkit/issues/2223)) ([54dcda4](https://github.com/fderuiter/imednet-toolkit/commit/54dcda482beddab1de3ae0bddc7a711c03e65eeb))
* isolate test paths and default DuckDB fixtures to in-memory mode ([#1739](https://github.com/fderuiter/imednet-toolkit/issues/1739)) ([e320d06](https://github.com/fderuiter/imednet-toolkit/commit/e320d06e9fc0684f8d4ca7e9c8c9e9611be55b69))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* normalize pagination bounds and filters in endpoint strategies ([#1918](https://github.com/fderuiter/imednet-toolkit/issues/1918)) ([add6048](https://github.com/fderuiter/imednet-toolkit/commit/add6048a46fb53011dc1b97c23328d961765d851))
* normalize UTC bounds and filter multi-item workflow sets locally ([#2182](https://github.com/fderuiter/imednet-toolkit/issues/2182)) ([20ee236](https://github.com/fderuiter/imednet-toolkit/commit/20ee23600dcd4e4ac5f89f1c41e2472d970d96bd))
* preserve uncommitted watermarks, recover stale leases, and chain sanitized batch causes ([#1955](https://github.com/fderuiter/imednet-toolkit/issues/1955)) ([cc69622](https://github.com/fderuiter/imednet-toolkit/commit/cc696223e5e0e3e4196f4c76f7ee0ce8f967c523))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))
* scope HTTP auth, isolate circuit breakers, and make job pollers cooperative ([#1947](https://github.com/fderuiter/imednet-toolkit/issues/1947)) ([e15e872](https://github.com/fderuiter/imednet-toolkit/commit/e15e8724825bae66d8a03bc0f2522e3bf1e9ffde))
* **sdtm:** coalesce DM in SdtmLineageSession and enforce SDTM v1.7 guards ([#2228](https://github.com/fderuiter/imednet-toolkit/issues/2228)) ([7247ccd](https://github.com/fderuiter/imednet-toolkit/commit/7247ccd90a52f9e9edf1c644a4673ba35adf174d))
* **sdtm:** domain-scoped lineage sessions, target watermarks, and sibling-aware DM voids ([#2239](https://github.com/fderuiter/imednet-toolkit/issues/2239)) ([01d9d52](https://github.com/fderuiter/imednet-toolkit/commit/01d9d52cb8550625e8672ff57acf2ac661a6b58d))
* **sdtm:** unify core SPI domain routing, chronological sequencing, and readiness gates ([#2135](https://github.com/fderuiter/imednet-toolkit/issues/2135)) ([032feaa](https://github.com/fderuiter/imednet-toolkit/commit/032feaa24e0cbb89db038b6bdbd94b62af5ec16f))
* **sdtm:** unify SPI SDTM pipeline and standards CLI ([#2105](https://github.com/fderuiter/imednet-toolkit/issues/2105)) ([a6d0dc4](https://github.com/fderuiter/imednet-toolkit/commit/a6d0dc4294408e91dfd8e0aa7a8010335c2d4f90))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** replace eval with restricted AST expression evaluation engine ([#1671](https://github.com/fderuiter/imednet-toolkit/issues/1671)) ([dccd8be](https://github.com/fderuiter/imednet-toolkit/commit/dccd8be5f64cdde01b7dc201903f1a3c611e548f))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** unify sink PHI resolution across store origins ([#2170](https://github.com/fderuiter/imednet-toolkit/issues/2170)) ([b4616d7](https://github.com/fderuiter/imednet-toolkit/commit/b4616d784e8f72bc622b1ee1d4f69ff1be7ab32a))
* **security:** validate and encode API path segments strictly ([#1968](https://github.com/fderuiter/imednet-toolkit/issues/1968)) ([78e605b](https://github.com/fderuiter/imednet-toolkit/commit/78e605bea40845d6a3130aafe432091b58357b49))
* selectively resolve job resultUrl diagnostics across TUI, CLI, and UAT ([#2224](https://github.com/fderuiter/imednet-toolkit/issues/2224)) ([73d3f8e](https://github.com/fderuiter/imednet-toolkit/commit/73d3f8ea1c97cb5da30e784c3798e738ca0d2561))
* unify batch result normalization and study-scoped PHI masking ([#2238](https://github.com/fderuiter/imednet-toolkit/issues/2238)) ([0cef0d7](https://github.com/fderuiter/imednet-toolkit/commit/0cef0d72921c4d938db58e455986b877b26d3996))
* unify chain sorting and revision invariants ([#2236](https://github.com/fderuiter/imednet-toolkit/issues/2236)) ([98c35eb](https://github.com/fderuiter/imednet-toolkit/commit/98c35ebeb915464a4903bbd2aa6d77b52a58eb3b))
* unify governance context and audit checks ([#2044](https://github.com/fderuiter/imednet-toolkit/issues/2044)) ([bcec554](https://github.com/fderuiter/imednet-toolkit/commit/bcec5541232e4e7be669b38fc3e3ce462ae42712))
* unify grid viewport state, detail modal, and pipe guards ([#2202](https://github.com/fderuiter/imednet-toolkit/issues/2202)) ([af18523](https://github.com/fderuiter/imednet-toolkit/commit/af18523f117b7d43d084384f669fc12838d98134))
* unify scoped SDTM, enrichment, and standards contracts ([#2186](https://github.com/fderuiter/imednet-toolkit/issues/2186)) ([564e297](https://github.com/fderuiter/imednet-toolkit/commit/564e2973cc43c4fb99b39209e55fdc1048d7acde))
* unify SDTM, naming convention, and CDISC exchange contracts ([#2205](https://github.com/fderuiter/imednet-toolkit/issues/2205)) ([321ce1e](https://github.com/fderuiter/imednet-toolkit/commit/321ce1e6018218ec175225ba5d6a27dade290ca0))
* unify write normalization, job polling, and SPI contracts ([#2064](https://github.com/fderuiter/imednet-toolkit/issues/2064)) ([8ea23fb](https://github.com/fderuiter/imednet-toolkit/commit/8ea23fb8806d8168a93705b09027ef53fa181334))
* **workflows:** align UAT workflows and edit-check verdicts ([#2049](https://github.com/fderuiter/imednet-toolkit/issues/2049)) ([fad9bb0](https://github.com/fderuiter/imednet-toolkit/commit/fad9bb05f17a33fede10dd97380fcf3d383ae4fb))
* **workflows:** convert duckdb_centralizer to lazy cached property ([#1705](https://github.com/fderuiter/imednet-toolkit/issues/1705)) ([9342249](https://github.com/fderuiter/imednet-toolkit/commit/93422498212f48006816c3f58db41f92ce14fbf4))
* **workflows:** deduplicate model aliases and normalize consumed keys in SDTM transformation ([#1821](https://github.com/fderuiter/imednet-toolkit/issues/1821)) ([ca73a42](https://github.com/fderuiter/imednet-toolkit/commit/ca73a42b7a55152394d8ed6e7e821a35675f522b))
* **workflows:** enforce server-side role validation in commit_config ([#1802](https://github.com/fderuiter/imednet-toolkit/issues/1802)) ([71257d0](https://github.com/fderuiter/imednet-toolkit/commit/71257d057b6f4fbb5ef4a01a942931a65b071dfa))
* **workflows:** exclude PHI mask sentinel in DuckDB silver view partitions ([#2335](https://github.com/fderuiter/imednet-toolkit/issues/2335)) ([4ac0829](https://github.com/fderuiter/imednet-toolkit/commit/4ac082971d93dadcef3d2d4d76db6efe51a86a7f))
* **workflows:** harden DuckDB audit timestamps and study isolation ([#2042](https://github.com/fderuiter/imednet-toolkit/issues/2042)) ([aff505e](https://github.com/fderuiter/imednet-toolkit/commit/aff505e132b9389df369b8c1af7684d06ce890b0))
* **workflows:** isolate TriageStore files per origin and redact comments ([#2197](https://github.com/fderuiter/imednet-toolkit/issues/2197)) ([7637b5c](https://github.com/fderuiter/imednet-toolkit/commit/7637b5ce6f8d3f7d412a9ca06c2a64628055204f))
* **workflows:** isolate UAT run state and poll verification jobs concurrently ([#1942](https://github.com/fderuiter/imednet-toolkit/issues/1942)) ([804aae4](https://github.com/fderuiter/imednet-toolkit/commit/804aae4293bd396f02c6a8970f5693a7038f5b8b))
* **workflows:** partition cache by origin with atomic sync ([#2059](https://github.com/fderuiter/imednet-toolkit/issues/2059)) ([5b40d35](https://github.com/fderuiter/imednet-toolkit/commit/5b40d355bfbf84c7e8cec5074cf26fe21419d1a9))
* **workflows:** persist DuckDB ingests with SQL baseline diffs and PHI normalization ([#2196](https://github.com/fderuiter/imednet-toolkit/issues/2196)) ([72bb918](https://github.com/fderuiter/imednet-toolkit/commit/72bb9184e6794590a310d7d9ca6ae802b343a82c))
* **workflows:** pin store origins and gate cache reconciliation ([#2158](https://github.com/fderuiter/imednet-toolkit/issues/2158)) ([3e093f8](https://github.com/fderuiter/imednet-toolkit/commit/3e093f86f5358debf77da666189167ed9f1ecc6b))
* **workflows:** set default state ledger path to user home directory ([#1814](https://github.com/fderuiter/imednet-toolkit/issues/1814)) ([71c090f](https://github.com/fderuiter/imednet-toolkit/commit/71c090f2f972582a11271ad8b2e588b612eb3a0b))
* **workflows:** sort null revisions first in DuckDB history ([#2326](https://github.com/fderuiter/imednet-toolkit/issues/2326)) ([66b4386](https://github.com/fderuiter/imednet-toolkit/commit/66b4386f8595f901f7037433cbbc361b6d18f739))
* **workflows:** stream sorted SDTM batches with ISO PHI redaction ([#1979](https://github.com/fderuiter/imednet-toolkit/issues/1979)) ([c52d849](https://github.com/fderuiter/imednet-toolkit/commit/c52d849e3ea1b0e9193457e8ed69f95ad2c7a05f))
* **workflows:** synthesize local UAT snapshots and fence running state leases ([#2128](https://github.com/fderuiter/imednet-toolkit/issues/2128)) ([eba52fb](https://github.com/fderuiter/imednet-toolkit/commit/eba52fb31a77ee5a4ca253bba39999b8afbea3c3))
* **workflows:** unify internal UAT contracts across workflow modules ([#2168](https://github.com/fderuiter/imednet-toolkit/issues/2168)) ([fdad5b1](https://github.com/fderuiter/imednet-toolkit/commit/fdad5b10e34e538c6c1d503987d1f16124310bb0))
* **workflows:** validate study context with validate_partition_key in ConfigVersionStore ([#1789](https://github.com/fderuiter/imednet-toolkit/issues/1789)) ([3b9009d](https://github.com/fderuiter/imednet-toolkit/commit/3b9009d46ef05ab3418c1dea656342563256e12e))
* **writes:** attach partial summaries to chunked write errors and guard single-job workflows ([#2060](https://github.com/fderuiter/imednet-toolkit/issues/2060)) ([6c8e834](https://github.com/fderuiter/imednet-toolkit/commit/6c8e834bad99d18dc4ab99fec40f7f868b01ded7))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* cache SDTM lineage in stream transactions ([#2208](https://github.com/fderuiter/imednet-toolkit/issues/2208)) ([b082a63](https://github.com/fderuiter/imednet-toolkit/commit/b082a63fad9f58f4ca5316a83109b67500734045))
* **export:** coordinate single-pass preparation across tabular exports ([#2067](https://github.com/fderuiter/imednet-toolkit/issues/2067)) ([658ae5e](https://github.com/fderuiter/imednet-toolkit/commit/658ae5ecc4c78aed899c666bb6511954ecdb4542))
* index open queries once and parallelize UAT verification requests ([#2109](https://github.com/fderuiter/imednet-toolkit/issues/2109)) ([3ac1bff](https://github.com/fderuiter/imednet-toolkit/commit/3ac1bff909c08145527e7526c70d6b40b6154a51))
* raise bulk page size to 500 and add bounded async page prefetching ([#2307](https://github.com/fderuiter/imednet-toolkit/issues/2307)) ([7eef59c](https://github.com/fderuiter/imednet-toolkit/commit/7eef59cf021cee2f5f5034aeab80718ed9cdf1fe))
* stream active record identifiers with lightweight projection ([#1663](https://github.com/fderuiter/imednet-toolkit/issues/1663)) ([e655612](https://github.com/fderuiter/imednet-toolkit/commit/e655612040ae94f4454325a5ba1a5cfb28827bab))
* **workflows,sinks:** memoize SQLite config store metadata and reuse sink mappers ([#2112](https://github.com/fderuiter/imednet-toolkit/issues/2112)) ([14bec22](https://github.com/fderuiter/imednet-toolkit/commit/14bec22a4df38a8f6f672656550d6455fef42c78))
* **workflows:** add constraint-aware filter pushdown and OR-chunked cache backfill ([#2305](https://github.com/fderuiter/imednet-toolkit/issues/2305)) ([6747482](https://github.com/fderuiter/imednet-toolkit/commit/67474828f96070c65c3b7a2550907009c72511cf))
* **workflows:** add scoped metadata caching and chunked thread offloading to AsyncRecordMapper ([#2321](https://github.com/fderuiter/imednet-toolkit/issues/2321)) ([c2038c0](https://github.com/fderuiter/imednet-toolkit/commit/c2038c0ee035e533f1813f2528800428d0eb4958))
* **workflows:** batch triage store reads and writes during sync ([#2275](https://github.com/fderuiter/imednet-toolkit/issues/2275)) ([50c84a4](https://github.com/fderuiter/imednet-toolkit/commit/50c84a4632b26e9333df777efb2cb3882e26d5b6))
* **workflows:** bulk insert revisions via columnar DuckDB staging ([#1948](https://github.com/fderuiter/imednet-toolkit/issues/1948)) ([ef1e7ee](https://github.com/fderuiter/imednet-toolkit/commit/ef1e7eeb1333d18d56340a46cc236b27bf0d902a))
* **workflows:** consolidate Airflow study checkpoints into one Variable ([#2057](https://github.com/fderuiter/imednet-toolkit/issues/2057)) ([ca7fdad](https://github.com/fderuiter/imednet-toolkit/commit/ca7fdad18b1299433b3166aed11412c8d8921250))
* **workflows:** deduplicate form model synthesis in hierarchy mapping ([#1785](https://github.com/fderuiter/imednet-toolkit/issues/1785)) ([b848c85](https://github.com/fderuiter/imednet-toolkit/commit/b848c85d2d037f41422cbefe3c17c8137cfbae08))
* **workflows:** eliminate redundant serialization and cache compiled logic ([#1656](https://github.com/fderuiter/imednet-toolkit/issues/1656)) ([6f4d7e8](https://github.com/fderuiter/imednet-toolkit/commit/6f4d7e878613349e50304c680d0201a6d1995118))
* **workflows:** materialize record_cache metadata and subject sort columns with composite indexes ([#2318](https://github.com/fderuiter/imednet-toolkit/issues/2318)) ([fc58888](https://github.com/fderuiter/imednet-toolkit/commit/fc588888a530f8f50f60738a0536423c2f314bc8))
* **workflows:** narrow SQLite lock scope to write transactions ([#1875](https://github.com/fderuiter/imednet-toolkit/issues/1875)) ([3a9833f](https://github.com/fderuiter/imednet-toolkit/commit/3a9833fa454a3e498d3864c9f312e40e145bc6d2))
* **workflows:** precompute model aliases and dispatch date parsing ([#1876](https://github.com/fderuiter/imednet-toolkit/issues/1876)) ([6f7ffba](https://github.com/fderuiter/imednet-toolkit/commit/6f7ffba3053b0012c29345190ff1c7db55ae0a5e))
* **workflows:** precompute normalized terminology lookups before validation loops ([#1726](https://github.com/fderuiter/imednet-toolkit/issues/1726)) ([933406b](https://github.com/fderuiter/imednet-toolkit/commit/933406b23bd49ade70f4661ce913aa76c63014ce))
* **workflows:** scope DuckDB chain validation and cache per-study PHI masks ([#2336](https://github.com/fderuiter/imednet-toolkit/issues/2336)) ([7ea6339](https://github.com/fderuiter/imednet-toolkit/commit/7ea63396403525726a2adb82ee7277c25c542481))
* **workflows:** switch SyncWorker to sync_records and sql count ([#1653](https://github.com/fderuiter/imednet-toolkit/issues/1653)) ([387602a](https://github.com/fderuiter/imednet-toolkit/commit/387602a61abae9f2cfe816a404f8f4aa660712e0))
* **workflows:** use set lookups for record criteria extraction ([#1720](https://github.com/fderuiter/imednet-toolkit/issues/1720)) ([21cbcf5](https://github.com/fderuiter/imednet-toolkit/commit/21cbcf5ed073fff8c0929459e236d42121aaebf1))


### Documentation

* align domain vocabulary across interfaces and models ([#1666](https://github.com/fderuiter/imednet-toolkit/issues/1666)) ([712409b](https://github.com/fderuiter/imednet-toolkit/commit/712409b7de232cdd710d4073bab4dd8276a77e9b))
* align guides, demos, and READMEs to current fixtures ([#2016](https://github.com/fderuiter/imednet-toolkit/issues/2016)) ([86c2aec](https://github.com/fderuiter/imednet-toolkit/commit/86c2aec01ba3cd2f1a640e23e39f53b3c019cc8b))
* curate README routes, wheel metadata, and validation gates ([#2045](https://github.com/fderuiter/imednet-toolkit/issues/2045)) ([17e94e4](https://github.com/fderuiter/imednet-toolkit/commit/17e94e4fbab0953f66dccdf4c79079947f08b7d6))

## [1.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v1.1.0...imednet-workflows-v1.2.0) (2026-11-23)


### Features

* add symmetric CSV upsert and schema-aware CLI dry-run ([#2026](https://github.com/fderuiter/imednet-toolkit/issues/2026)) ([c8bb983](https://github.com/fderuiter/imednet-toolkit/commit/c8bb983c0cee63ecaf5e9f2202c712491a0dd351))
* add tabular record import and CLI write commands ([#1978](https://github.com/fderuiter/imednet-toolkit/issues/1978)) ([358fbb9](https://github.com/fderuiter/imednet-toolkit/commit/358fbb9191035135056cd9513bdeaa281cb4ffe0))
* **airflow:** align Airflow 3 provider UI metadata, template fields, and SQL exports ([#1999](https://github.com/fderuiter/imednet-toolkit/issues/1999)) ([fb5b4c0](https://github.com/fderuiter/imednet-toolkit/commit/fb5b4c0dcf68200855f79f00e0bf75ef07e3eb65))
* centralize batch coordination and job error diagnostics ([#1909](https://github.com/fderuiter/imednet-toolkit/issues/1909)) ([20232c6](https://github.com/fderuiter/imednet-toolkit/commit/20232c6729f185cf7941cf9585ba1bd9ec089dcb))
* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* **cli:** implement live ANSI terminal progress rendering with poller integration ([#1852](https://github.com/fderuiter/imednet-toolkit/issues/1852)) ([9ea62ef](https://github.com/fderuiter/imednet-toolkit/commit/9ea62ef13339f034e983d8af5b7ba1e1b2048408))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* embed lifecycle invariants in domain models and stores ([#1915](https://github.com/fderuiter/imednet-toolkit/issues/1915)) ([2154ff4](https://github.com/fderuiter/imednet-toolkit/commit/2154ff4479fcee63d70d55407694af3e1d7e3ab9))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* merge tabular records with Snowflake schema evolution ([a596cc1](https://github.com/fderuiter/imednet-toolkit/commit/a596cc154cc426f5c3c51139139b281e0951c1ca))
* unify DataDictionary validation with XML rule evaluator ([#1913](https://github.com/fderuiter/imednet-toolkit/issues/1913)) ([2595f8e](https://github.com/fderuiter/imednet-toolkit/commit/2595f8e43ccf70f03dbe94ae3200143cdbfefb19))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))
* **workflows:** add interactive console wizards and parameter validation ([#1843](https://github.com/fderuiter/imednet-toolkit/issues/1843)) ([c78001a](https://github.com/fderuiter/imednet-toolkit/commit/c78001afa5bd8f120fbe8605fab2d01c7f60f915))
* **workflows:** add SQLite sync epoch state machine and SyncWorker lifecycle ([#1959](https://github.com/fderuiter/imednet-toolkit/issues/1959)) ([f1b42b8](https://github.com/fderuiter/imednet-toolkit/commit/f1b42b8f6e6b8dc374fe7e9d5057e803b65e2b6a))
* **workflows:** add vital signs (VS) SDTM domain specification ([#1796](https://github.com/fderuiter/imednet-toolkit/issues/1796)) ([8e5389c](https://github.com/fderuiter/imednet-toolkit/commit/8e5389c8758ba7378e2446abaf8bf2333d2a8192))
* **workflows:** bridge QueryManagementWorkflow to TriageStore with schema v2 ([#1977](https://github.com/fderuiter/imednet-toolkit/issues/1977)) ([62e5694](https://github.com/fderuiter/imednet-toolkit/commit/62e56947ab9a78b04d0c4381479a957543b9de88))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))
* **workflows:** register missing workflow entrypoints and add contract parity test ([#1775](https://github.com/fderuiter/imednet-toolkit/issues/1775)) ([562ca4f](https://github.com/fderuiter/imednet-toolkit/commit/562ca4f5462e18635e0438526246e71fb9c8f5dd))
* **workflows:** support optional flags in subject-data CLI ([#1820](https://github.com/fderuiter/imednet-toolkit/issues/1820)) ([62cc9c3](https://github.com/fderuiter/imednet-toolkit/commit/62cc9c39995b71e85ca3c09ba5638b24d4b4a4f4))


### Bug Fixes

* **airflow:** repair Airflow 3 provider discovery, XCom checkpoints, and DuckDB dispatch ([#1970](https://github.com/fderuiter/imednet-toolkit/issues/1970)) ([e778b17](https://github.com/fderuiter/imednet-toolkit/commit/e778b17e91025a11e0aeb11d8eee8d558cb09700))
* **airflow:** use Airflow Variable checkpoints and verify Job resultUrl ([#1995](https://github.com/fderuiter/imednet-toolkit/issues/1995)) ([ce2e65c](https://github.com/fderuiter/imednet-toolkit/commit/ce2e65c14ce46ad999d80498d4f78d9d0fcbc7d2))
* align filters, exports, and DuckDB revision schemas ([478f0fb](https://github.com/fderuiter/imednet-toolkit/commit/478f0fb44d34ffba811cfe816bc2865848106582))
* **cli:** thread endpoint filter allowlists through CLI preflight ([bee7d00](https://github.com/fderuiter/imednet-toolkit/commit/bee7d00fcc205c4acfdcdd256a3d0eb2a391d859))
* **cli:** unify CLI contracts in core SPI ([#1960](https://github.com/fderuiter/imednet-toolkit/issues/1960)) ([7f0c9fa](https://github.com/fderuiter/imednet-toolkit/commit/7f0c9fa742facb4c72c5beeae2ef9adc90434d82))
* **cli:** unify CLI output and format contracts via SPI ([#1987](https://github.com/fderuiter/imednet-toolkit/issues/1987)) ([2caa9c6](https://github.com/fderuiter/imednet-toolkit/commit/2caa9c6c14a61b73739bba133fdb222e1b217b97))
* **cli:** unify terminal policy with opt-out interactive mode ([#1888](https://github.com/fderuiter/imednet-toolkit/issues/1888)) ([066801e](https://github.com/fderuiter/imednet-toolkit/commit/066801e349af5b96b543b7e261aad7b06c9d879e))
* **core:** align dynamic stubs and endpoint contracts ([#1967](https://github.com/fderuiter/imednet-toolkit/issues/1967)) ([429b69c](https://github.com/fderuiter/imednet-toolkit/commit/429b69c68b23896e18962b83cea88c9d649aa56a))
* **core:** restrict evaluator method calls to safe allowlist ([#1806](https://github.com/fderuiter/imednet-toolkit/issues/1806)) ([980cb31](https://github.com/fderuiter/imednet-toolkit/commit/980cb315882a9c5df17429beb09e8524f3e339fd))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* enforce endpoint filter registries and list-only contracts ([#1893](https://github.com/fderuiter/imednet-toolkit/issues/1893)) ([ed927c0](https://github.com/fderuiter/imednet-toolkit/commit/ed927c0f67f9983cc1ba38fb0b0b5df95358ea87))
* **export:** reconcile incremental exports directly in destination files ([#1964](https://github.com/fderuiter/imednet-toolkit/issues/1964)) ([f8a7758](https://github.com/fderuiter/imednet-toolkit/commit/f8a775886c2c94910ac9853afc0f1266b318ac18))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* normalize pagination bounds and filters in endpoint strategies ([#1918](https://github.com/fderuiter/imednet-toolkit/issues/1918)) ([add6048](https://github.com/fderuiter/imednet-toolkit/commit/add6048a46fb53011dc1b97c23328d961765d851))
* preserve uncommitted watermarks, recover stale leases, and chain sanitized batch causes ([#1955](https://github.com/fderuiter/imednet-toolkit/issues/1955)) ([cc69622](https://github.com/fderuiter/imednet-toolkit/commit/cc696223e5e0e3e4196f4c76f7ee0ce8f967c523))
* scope HTTP auth, isolate circuit breakers, and make job pollers cooperative ([#1947](https://github.com/fderuiter/imednet-toolkit/issues/1947)) ([e15e872](https://github.com/fderuiter/imednet-toolkit/commit/e15e8724825bae66d8a03bc0f2522e3bf1e9ffde))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** validate and encode API path segments strictly ([#1968](https://github.com/fderuiter/imednet-toolkit/issues/1968)) ([78e605b](https://github.com/fderuiter/imednet-toolkit/commit/78e605bea40845d6a3130aafe432091b58357b49))
* unify governance context and audit checks ([#2044](https://github.com/fderuiter/imednet-toolkit/issues/2044)) ([bcec554](https://github.com/fderuiter/imednet-toolkit/commit/bcec5541232e4e7be669b38fc3e3ce462ae42712))
* **workflows:** align UAT workflows and edit-check verdicts ([#2049](https://github.com/fderuiter/imednet-toolkit/issues/2049)) ([fad9bb0](https://github.com/fderuiter/imednet-toolkit/commit/fad9bb05f17a33fede10dd97380fcf3d383ae4fb))
* **workflows:** deduplicate model aliases and normalize consumed keys in SDTM transformation ([#1821](https://github.com/fderuiter/imednet-toolkit/issues/1821)) ([ca73a42](https://github.com/fderuiter/imednet-toolkit/commit/ca73a42b7a55152394d8ed6e7e821a35675f522b))
* **workflows:** enforce server-side role validation in commit_config ([#1802](https://github.com/fderuiter/imednet-toolkit/issues/1802)) ([71257d0](https://github.com/fderuiter/imednet-toolkit/commit/71257d057b6f4fbb5ef4a01a942931a65b071dfa))
* **workflows:** isolate UAT run state and poll verification jobs concurrently ([#1942](https://github.com/fderuiter/imednet-toolkit/issues/1942)) ([804aae4](https://github.com/fderuiter/imednet-toolkit/commit/804aae4293bd396f02c6a8970f5693a7038f5b8b))
* **workflows:** set default state ledger path to user home directory ([#1814](https://github.com/fderuiter/imednet-toolkit/issues/1814)) ([71c090f](https://github.com/fderuiter/imednet-toolkit/commit/71c090f2f972582a11271ad8b2e588b612eb3a0b))
* **workflows:** stream sorted SDTM batches with ISO PHI redaction ([#1979](https://github.com/fderuiter/imednet-toolkit/issues/1979)) ([c52d849](https://github.com/fderuiter/imednet-toolkit/commit/c52d849e3ea1b0e9193457e8ed69f95ad2c7a05f))
* **workflows:** validate study context with validate_partition_key in ConfigVersionStore ([#1789](https://github.com/fderuiter/imednet-toolkit/issues/1789)) ([3b9009d](https://github.com/fderuiter/imednet-toolkit/commit/3b9009d46ef05ab3418c1dea656342563256e12e))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* **workflows:** bulk insert revisions via columnar DuckDB staging ([#1948](https://github.com/fderuiter/imednet-toolkit/issues/1948)) ([ef1e7ee](https://github.com/fderuiter/imednet-toolkit/commit/ef1e7eeb1333d18d56340a46cc236b27bf0d902a))
* **workflows:** deduplicate form model synthesis in hierarchy mapping ([#1785](https://github.com/fderuiter/imednet-toolkit/issues/1785)) ([b848c85](https://github.com/fderuiter/imednet-toolkit/commit/b848c85d2d037f41422cbefe3c17c8137cfbae08))
* **workflows:** narrow SQLite lock scope to write transactions ([#1875](https://github.com/fderuiter/imednet-toolkit/issues/1875)) ([3a9833f](https://github.com/fderuiter/imednet-toolkit/commit/3a9833fa454a3e498d3864c9f312e40e145bc6d2))
* **workflows:** precompute model aliases and dispatch date parsing ([#1876](https://github.com/fderuiter/imednet-toolkit/issues/1876)) ([6f7ffba](https://github.com/fderuiter/imednet-toolkit/commit/6f7ffba3053b0012c29345190ff1c7db55ae0a5e))


### Documentation

* align guides, demos, and READMEs to current fixtures ([#2016](https://github.com/fderuiter/imednet-toolkit/issues/2016)) ([86c2aec](https://github.com/fderuiter/imednet-toolkit/commit/86c2aec01ba3cd2f1a640e23e39f53b3c019cc8b))

## [1.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v1.0.0...imednet-workflows-v1.1.0) (2026-11-16)


### Features

* integrate typed job polling and CLI JSON contracts ([#1750](https://github.com/fderuiter/imednet-toolkit/issues/1750)) ([72e8957](https://github.com/fderuiter/imednet-toolkit/commit/72e8957959159467c22875757526ac0d232e5a38))
* native CDISC ODM XML serialization and SDTM domain mapper ([#1745](https://github.com/fderuiter/imednet-toolkit/issues/1745)) ([426723d](https://github.com/fderuiter/imednet-toolkit/commit/426723d8bb1b5c95843fb81960ad3ccdafc95147))
* **standards:** implement CDASH and SDTM deterministic normalization engine ([#1744](https://github.com/fderuiter/imednet-toolkit/issues/1744)) ([c1ba240](https://github.com/fderuiter/imednet-toolkit/commit/c1ba240565c08f7fb04563fc95b896e729990018))
* **uat:** implement in-engine state machine and monotonic job updates ([#1715](https://github.com/fderuiter/imednet-toolkit/issues/1715)) ([78855ab](https://github.com/fderuiter/imednet-toolkit/commit/78855abd570e2da4c40b9bb96be63e148a215a40))


### Bug Fixes

* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* isolate test paths and default DuckDB fixtures to in-memory mode ([#1739](https://github.com/fderuiter/imednet-toolkit/issues/1739)) ([e320d06](https://github.com/fderuiter/imednet-toolkit/commit/e320d06e9fc0684f8d4ca7e9c8c9e9611be55b69))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))


### Performance Improvements

* **workflows:** precompute normalized terminology lookups before validation loops ([#1726](https://github.com/fderuiter/imednet-toolkit/issues/1726)) ([933406b](https://github.com/fderuiter/imednet-toolkit/commit/933406b23bd49ade70f4661ce913aa76c63014ce))
* **workflows:** use set lookups for record criteria extraction ([#1720](https://github.com/fderuiter/imednet-toolkit/issues/1720)) ([21cbcf5](https://github.com/fderuiter/imednet-toolkit/commit/21cbcf5ed073fff8c0929459e236d42121aaebf1))

## [1.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v0.8.0...imednet-workflows-v1.0.0) (2026-11-15)


### ⚠ BREAKING CHANGES

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Bug Fixes

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))
* **workflows:** convert duckdb_centralizer to lazy cached property ([#1705](https://github.com/fderuiter/imednet-toolkit/issues/1705)) ([9342249](https://github.com/fderuiter/imednet-toolkit/commit/93422498212f48006816c3f58db41f92ce14fbf4))

## [0.8.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v0.7.0...imednet-workflows-v0.8.0) (2026-11-15)


### Features

* query lifecycle state machine with formal discrepancy status enum ([#1673](https://github.com/fderuiter/imednet-toolkit/issues/1673)) ([9176fe3](https://github.com/fderuiter/imednet-toolkit/commit/9176fe363ba7d3425f9d6996e69b6896e0faf7ef))
* validate deterministic status transitions in TriageStore ([#1655](https://github.com/fderuiter/imednet-toolkit/issues/1655)) ([3afdb60](https://github.com/fderuiter/imednet-toolkit/commit/3afdb60a3f13d34d793cd6b3f1661c99dca5245b))
* **workflows:** concurrent batch job polling for bulk record submission ([#1651](https://github.com/fderuiter/imednet-toolkit/issues/1651)) ([ac5411a](https://github.com/fderuiter/imednet-toolkit/commit/ac5411add039fc77a9714cf5eeec84d5a098663c))
* **workflows:** implement stream execution state machine with atomic transaction guards ([#1659](https://github.com/fderuiter/imednet-toolkit/issues/1659)) ([f379d13](https://github.com/fderuiter/imednet-toolkit/commit/f379d13eb492682ab27db12dcf9c9e59c9a8cba1))


### Bug Fixes

* **deps:** relax filelock constraint and upgrade vulnerable runtime packages ([#1672](https://github.com/fderuiter/imednet-toolkit/issues/1672)) ([efc39d3](https://github.com/fderuiter/imednet-toolkit/commit/efc39d3cd17d06af71268657c9b5862003fc014f))
* **export:** validate SQL identifiers, directory paths, and study keys in DuckDB queries ([#1657](https://github.com/fderuiter/imednet-toolkit/issues/1657)) ([39eaa07](https://github.com/fderuiter/imednet-toolkit/commit/39eaa076b4a09e41f862f4c1b670c47c9e6888fa))
* **security:** replace eval with restricted AST expression evaluation engine ([#1671](https://github.com/fderuiter/imednet-toolkit/issues/1671)) ([dccd8be](https://github.com/fderuiter/imednet-toolkit/commit/dccd8be5f64cdde01b7dc201903f1a3c611e548f))


### Performance Improvements

* stream active record identifiers with lightweight projection ([#1663](https://github.com/fderuiter/imednet-toolkit/issues/1663)) ([e655612](https://github.com/fderuiter/imednet-toolkit/commit/e655612040ae94f4454325a5ba1a5cfb28827bab))
* **workflows:** eliminate redundant serialization and cache compiled logic ([#1656](https://github.com/fderuiter/imednet-toolkit/issues/1656)) ([6f4d7e8](https://github.com/fderuiter/imednet-toolkit/commit/6f4d7e878613349e50304c680d0201a6d1995118))
* **workflows:** switch SyncWorker to sync_records and sql count ([#1653](https://github.com/fderuiter/imednet-toolkit/issues/1653)) ([387602a](https://github.com/fderuiter/imednet-toolkit/commit/387602a61abae9f2cfe816a404f8f4aa660712e0))


### Documentation

* align domain vocabulary across interfaces and models ([#1666](https://github.com/fderuiter/imednet-toolkit/issues/1666)) ([712409b](https://github.com/fderuiter/imednet-toolkit/commit/712409b7de232cdd710d4073bab4dd8276a77e9b))

## [0.7.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-workflows-v0.6.0...imednet-workflows-v0.7.0) (2026-09-10)


### Features

* 🛠️ SyntheticRecordGenerator — Variable-type-aware test payload generation ([6ccf96b](https://github.com/fderuiter/imednet-toolkit/commit/6ccf96b6c09598ed9e5d4cc828918b925c240c43))
* add StudySchemaInspector workflow and snapshot model ([3dfde3b](https://github.com/fderuiter/imednet-toolkit/commit/3dfde3b306e4c006348f8d7bcc4481d855a4c729))
* add UAT specification models and tests ([5c1add5](https://github.com/fderuiter/imednet-toolkit/commit/5c1add56fde62f5775570b4cde8f95cf25e1e76b))
* address PR feedback for UATWorkflow orchestrator ([432d8b8](https://github.com/fderuiter/imednet-toolkit/commit/432d8b8a06c1328fcbc2e69979037504ebf62057))
* BulkRecordSubmissionWorkflow implementation and CI fix ([aae4179](https://github.com/fderuiter/imednet-toolkit/commit/aae41797e37246bf5d18927272d21c8b466417e5))
* BulkRecordSubmissionWorkflow implementation with linting fixes ([0fc5333](https://github.com/fderuiter/imednet-toolkit/commit/0fc533345d4a38cf6244af48a5aa223493481d86))
* BulkRecordSubmissionWorkflow implementation with mypy fix ([33b793b](https://github.com/fderuiter/imednet-toolkit/commit/33b793b52dfea469195f9b9394345ccdbcc51d7e))
* **core:** implement granular entrypoint registry architecture for workflows ([da4b60d](https://github.com/fderuiter/imednet-toolkit/commit/da4b60d8568254b316284d9c89c89cf860a64f41))
* enforce boundary isolation and align downstream utility logic ([dd39824](https://github.com/fderuiter/imednet-toolkit/commit/dd398240a87fa9f2e4a79e7f42febd170eed9d9d))
* enforce documentation presence for all workspace packages ([#1431](https://github.com/fderuiter/imednet-toolkit/issues/1431)) ([9e45d79](https://github.com/fderuiter/imednet-toolkit/commit/9e45d796714e24724ff6a35c85e92cc6602cea32))
* Enhanced JobPoller with progress callbacks and concurrent polling ([5706387](https://github.com/fderuiter/imednet-toolkit/commit/5706387bcef313fdbfe5b5f5ba08f139448ca30c))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef8d1eb](https://github.com/fderuiter/imednet-toolkit/commit/ef8d1ebf948865d456ccd46b71b0439d5bd88b90))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef6fcea](https://github.com/fderuiter/imednet-toolkit/commit/ef6fceabd5acfa823321c54852a0dea64e61778d))
* enrich JobStatus object with auto-parsed results and metadata ([84d6083](https://github.com/fderuiter/imednet-toolkit/commit/84d6083b6f645b43bf5760da4711ea2981af93b0))
* implement Enterprise Managed Portal with SSO and multi-tenancy ([72bd4d3](https://github.com/fderuiter/imednet-toolkit/commit/72bd4d32d7f095920551ec561821fa03229a61d3))
* implement platform shared db connection, unified sink template, and UI component gallery ([ff99calf](https://github.com/fderuiter/imednet-toolkit/commit/ff99caf7ffeda68aa8bd8f8bc494b1e3cb9eb7b5))
* implement pluggable state provider architecture with airflow xcom backend ([8ac81f9](https://github.com/fderuiter/imednet-toolkit/commit/8ac81f98756204a2ed0b8e74840fdac5d8d63b28))
* implement protocol-validated direct SDK registration ([63ea455](https://github.com/fderuiter/imednet-toolkit/commit/63ea455b59405c77e24ee15d31a2affdf4fdd236))
* schedule daily smoke tests and standardize pipeline secrets ([#1470](https://github.com/fderuiter/imednet-toolkit/issues/1470)) ([e47dc1c](https://github.com/fderuiter/imednet-toolkit/commit/e47dc1c67631a4301a3973c77948a14f7f03b89f))
* UATWorkflow — End-to-end UAT orchestrator composing inspect, generate, execute, and monitor phases ([8ce8fd5](https://github.com/fderuiter/imednet-toolkit/commit/8ce8fd5a86e5c6ecdae974fd4e883d423642b8ed))
* UATWorkflow — End-to-end UAT orchestrator composing inspect, generate, finalize, and monitor phases ([34ec232](https://github.com/fderuiter/imednet-toolkit/commit/34ec2326d58ca29d1db4e2cb452315dc5b3ddfa3))


### Bug Fixes

* bypass respx_mock guard in live test suite via path-based detection ([73d85de](https://github.com/fderuiter/imednet-toolkit/commit/73d85de20125d15e948151a15b4d2900bf1b00db))
* **ci:** resolve Semgrep false positives in duckdb_centralizer.py ([52e2355](https://github.com/fderuiter/imednet-toolkit/commit/52e235524bfe62d954e661aa6f4c62a249343b0a))
* **ci:** resolve Smoke Test failure and refine StudySchemaInspector ([7dbf2db](https://github.com/fderuiter/imednet-toolkit/commit/7dbf2dbcfecec99e3bb3cc9cf76ef92e3fa66f83))
* **ci:** restore test coverage and resolve CI failures ([a1daedc](https://github.com/fderuiter/imednet-toolkit/commit/a1daedc4405bf935f175cd0585785293f52a5943))
* correct job poller entry points to reference package root ([9150c49](https://github.com/fderuiter/imednet-toolkit/commit/9150c49a538989e3acb91081e43e0737087e683c))
* **plugins-workflows:** resolve mypy type error in record_mapper.py ([7acb07e](https://github.com/fderuiter/imednet-toolkit/commit/7acb07ebea2810cee5a3ba14676dba94eafc0562))
* **plugins-workflows:** resolve ruff SLF001 private member access ([2bf6f9e](https://github.com/fderuiter/imednet-toolkit/commit/2bf6f9ead25d3269bfe4ed0865217b67beb812bf))
* reconcile cross-platform dependencies, linter rules, and verification gates ([91ccda7](https://github.com/fderuiter/imednet-toolkit/commit/91ccda7f6b87ce9ed555c19d9099a5de044b7ab9))
* refine StudySchemaInspector typing and cache docs ([b9b5ab6](https://github.com/fderuiter/imednet-toolkit/commit/b9b5ab640d126089ffbd363c6e4478e459eaa32a))
* remove subjectKey from RegisterSubjectRequest to fix subject registration ([a5d8b34](https://github.com/fderuiter/imednet-toolkit/commit/a5d8b34cf58ba784687071dea07c7012e6ed5003))
* resolve iterator regressions in CLI and workflows ([be6c52c](https://github.com/fderuiter/imednet-toolkit/commit/be6c52c49fed2663f20c45df03e79994bb30bd60))
* resolve NoneType AttributeErrors in live integration tests ([db27fbd](https://github.com/fderuiter/imednet-toolkit/commit/db27fbddfd05406ac61d8737694e2a17fcd37b2b))
* resolve ruff formatting, missing docstrings, and pin numpy to fix mypy failures in CI ([9166e51](https://github.com/fderuiter/imednet-toolkit/commit/9166e51751898090949849c2dae56a6e78b623f9))
* use timezone-aware generated_at default ([8c14632](https://github.com/fderuiter/imednet-toolkit/commit/8c14632e70fe0d31ba77045c1f25d1987ab54b18))


### Documentation

* 🖊️ Scribe: Comprehensive update of docstring placeholders ([4e13f4b](https://github.com/fderuiter/imednet-toolkit/commit/4e13f4b28b6343e1eb402c255081f24e2212d491))
* 🖊️ Scribe: Comprehensive update of docstring placeholders and fix formatting ([7bb3808](https://github.com/fderuiter/imednet-toolkit/commit/7bb3808e8dabdfc88a20e7151506d99ab21f4391))
* add comprehensive self-contained READMEs for Airflow provider, Sinks plugin, and Workflows plugin ([452066a](https://github.com/fderuiter/imednet-toolkit/commit/452066a973b1d74c2a71fbbdd4a854da27b0b96b))
* enforce strict docstring governance and fix sphinx warnings ([34ae046](https://github.com/fderuiter/imednet-toolkit/commit/34ae046911e03b978eb5c237508d5241bd4ab3d8))
* fix documentation build errors and native callouts ([#1432](https://github.com/fderuiter/imednet-toolkit/issues/1432)) ([77238da](https://github.com/fderuiter/imednet-toolkit/commit/77238da2a888f7419dc6d468c5e0cdc5988c2429))

## [0.6.0](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-workflows-v0.5.3...imednet-workflows-v0.6.0) (2026-05-27)


### Features

* add records cache and schema profiler scaffolding ([ed64413](https://github.com/fderuiter/imednet-python-sdk/commit/ed64413c1601da46ce357b70c3376b71e040295c))
* add standards profiles and readiness validation ([33356c7](https://github.com/fderuiter/imednet-python-sdk/commit/33356c713b57d4a3091bc093eb14c4f16681fee5))
* add triage schemas, store, and review workbench scaffolding ([45d937b](https://github.com/fderuiter/imednet-python-sdk/commit/45d937b35d340d7ff38d6514fa8eec282e64ef1b))
* finalize records cache and schema profiler ([d02c747](https://github.com/fderuiter/imednet-python-sdk/commit/d02c747dc83dc1dbf1a3f990ffad3a06ac170f5c))
* **governance:** add config version control, publisher wizard, and data lineage modules ([c6bce78](https://github.com/fderuiter/imednet-python-sdk/commit/c6bce78f231959db37cf996fe7026b25bcdde99a))
* **performance:** add sync worker, chunked workflows, and paginated guardrails ([fb76e71](https://github.com/fderuiter/imednet-python-sdk/commit/fb76e71fa2851dda11e8910b55533abe99291616))
* stateful incremental tracker 987 ([#1084](https://github.com/fderuiter/imednet-python-sdk/issues/1084)) ([e67eb80](https://github.com/fderuiter/imednet-python-sdk/commit/e67eb802a32541acf95f90fd1e605559ff1dd96f))
* stream chunked workflow exports ([2feacec](https://github.com/fderuiter/imednet-python-sdk/commit/2feacec8f4921e6fefb9bb70051293686413897d))
* **streamlit:** implement Query Status Overview dashboard page ([#1045](https://github.com/fderuiter/imednet-python-sdk/issues/1045)) ([68b0591](https://github.com/fderuiter/imednet-python-sdk/commit/68b0591ef1b0bcdfadbb50b29f724b98f89ced22))
* **workflows:** add canonical extraction engine ([d78216e](https://github.com/fderuiter/imednet-python-sdk/commit/d78216e08dfcb777bbc8dfb7a91484f6e226d8c6))
* **workflows:** add DuckDBIngestionWorkflow for incremental eCRF bronze/silver centralization ([#1027](https://github.com/fderuiter/imednet-python-sdk/issues/1027)) ([58ffb7b](https://github.com/fderuiter/imednet-python-sdk/commit/58ffb7befb552d1855528abd3584e077e704de61))
* **workflows:** harden config version control ledger integrity ([c6ca772](https://github.com/fderuiter/imednet-python-sdk/commit/c6ca7721f80ae9de0fc18022122c545c9910b4c2))
* **workflows:** harden local triage store with WAL-safe writes, schema migration, and redacted errors ([#1144](https://github.com/fderuiter/imednet-python-sdk/issues/1144)) ([c3d5978](https://github.com/fderuiter/imednet-python-sdk/commit/c3d5978b626962f0bbb54bdb7d08221feb845ba3))


### Bug Fixes

* **governance:** replace old-style generics and improve exception messages in governance modules ([9a346fe](https://github.com/fderuiter/imednet-python-sdk/commit/9a346fecaaf5603da72165631d83af17713ed293))
* serialize SQLite WAL init per DB path to prevent concurrent lock errors ([f6e6991](https://github.com/fderuiter/imednet-python-sdk/commit/f6e69915ea999413e329b8eff9156fc4ff1cdd9c))


### Documentation

* clarify chunked workflow streaming APIs ([fe70965](https://github.com/fderuiter/imednet-python-sdk/commit/fe709657f08a62942e20ba1d05b3b08935418f84))

## [0.5.3](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-workflows-v0.5.2...imednet-workflows-v0.5.3) (2026-05-21)


### Bug Fixes

* tighten sync-async workflow typing boundaries ([5dead1c6](https://github.com/fderuiter/imednet-python-sdk/commit/5ded1c61a65b6376b264d9b9d4dd5658aa78c831))

## [0.5.2](https://github.com/fderuiter/imednet-python-sdk/compare/imednet-workflows-v0.5.1...imednet-workflows-v0.5.2) (2026-05-13)


### Bug Fixes

* tighten workflow init errors and airflow s3 fallback messaging ([b706b3c](https://github.com/fderuiter/imednet-python-sdk/commit/b706b3c04691566b5fd6c632a93eaea30307e419))
