# Changelog

## [2.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v2.1.0...imednet-plugins-sinks-v2.2.0) (2027-01-02)


### Features

* **deps:** support pandas 3, DuckDB 2, PyArrow 26 and HTTPX 0.29 ([#2560](https://github.com/fderuiter/imednet-toolkit/issues/2560)) ([d7200c1](https://github.com/fderuiter/imednet-toolkit/commit/d7200c10d665411beec39b3a40579f9609652985))


### Bug Fixes

* **sinks:** redact credentials in Neo4j and MongoDB sink config repr ([#2525](https://github.com/fderuiter/imednet-toolkit/issues/2525)) ([35b08d1](https://github.com/fderuiter/imednet-toolkit/commit/35b08d1d643711d8cc90d292389340339c4b2969))

## [2.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v2.0.1...imednet-plugins-sinks-v2.1.0) (2026-12-19)


### Features

* validate SDTM domains and emit stderr export summaries ([#2409](https://github.com/fderuiter/imednet-toolkit/issues/2409)) ([0ee858a](https://github.com/fderuiter/imednet-toolkit/commit/0ee858a2c97ce4c7f2a3035b987cb1d207554137))


### Bug Fixes

* **sinks:** pass study-scoped sensitivity registry to raw warehouse post-processing ([#2448](https://github.com/fderuiter/imednet-toolkit/issues/2448)) ([5c30912](https://github.com/fderuiter/imednet-toolkit/commit/5c30912567c902f9c8164ae17ffb8b9178fa14bc))


### Performance Improvements

* defer SDTM lineage writes to session flush with incremental tombstones ([#2400](https://github.com/fderuiter/imednet-toolkit/issues/2400)) ([1ee11df](https://github.com/fderuiter/imednet-toolkit/commit/1ee11dfe794ff80957b058ce2f8a2c78715d5ec3))
* expose dirty-subject prior DM key lookup on SdtmLineageSession ([#2401](https://github.com/fderuiter/imednet-toolkit/issues/2401)) ([00aef53](https://github.com/fderuiter/imednet-toolkit/commit/00aef53849d5b7f160ef261e581fff477709be2f))
* **sinks:** consolidate watermark seeding into single multi-domain queries ([#2460](https://github.com/fderuiter/imednet-toolkit/issues/2460)) ([cc4efd3](https://github.com/fderuiter/imednet-toolkit/commit/cc4efd306484cab0471cac1c43542eac89494afb))

## [2.0.1](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v2.0.0...imednet-plugins-sinks-v2.0.1) (2026-12-14)


### Bug Fixes

* **export:** use canonical facade methods in async tabular exporters ([#2353](https://github.com/fderuiter/imednet-toolkit/issues/2353)) ([83e545c](https://github.com/fderuiter/imednet-toolkit/commit/83e545c1af94ff142dafb009619858db44eeadd1))
* **sinks:** centralize SPI mapper lifecycle and label-aware columnar masking ([#2380](https://github.com/fderuiter/imednet-toolkit/issues/2380)) ([1be3d50](https://github.com/fderuiter/imednet-toolkit/commit/1be3d50a8274564b8f711c84b781123ebde971e1))

## [2.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v1.1.0...imednet-plugins-sinks-v2.0.0) (2026-12-13)


### ⚠ BREAKING CHANGES

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Features

* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* merge tabular records with Snowflake schema evolution ([a596cc1](https://github.com/fderuiter/imednet-toolkit/commit/a596cc154cc426f5c3c51139139b281e0951c1ca))
* **sinks:** add shared AsyncExportSink offload hooks and MongoDB fixes ([#2340](https://github.com/fderuiter/imednet-toolkit/issues/2340)) ([8f4e3ca](https://github.com/fderuiter/imednet-toolkit/commit/8f4e3cada1c7896eafb764f37aba0b782c0943fa))
* **spi:** introduce formal SPI sink_base and dynamic entry point discovery ([#1773](https://github.com/fderuiter/imednet-toolkit/issues/1773)) ([f5817de](https://github.com/fderuiter/imednet-toolkit/commit/f5817de89f43a6f0916cfb8604e1f55c7c2afca7))
* unify async-first core engine and native async database sinks ([#2190](https://github.com/fderuiter/imednet-toolkit/issues/2190)) ([906c493](https://github.com/fderuiter/imednet-toolkit/commit/906c493a9f840a21690f5b6149541e675b8a4bf0))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))
* **validation:** enforce structured hard-error blocking in quality gate ([#2332](https://github.com/fderuiter/imednet-toolkit/issues/2332)) ([2bd069e](https://github.com/fderuiter/imednet-toolkit/commit/2bd069eb6cbb499302406e2d8aa95ffbad6c9692))
* **validation:** propagate capability warnings and empirical readiness scores ([#2252](https://github.com/fderuiter/imednet-toolkit/issues/2252)) ([cea7fdc](https://github.com/fderuiter/imednet-toolkit/commit/cea7fdcc0605202482ef9d52cbfc319bcd9090e1))


### Bug Fixes

* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* **airflow:** sync provider aliases and isolate dummy-Airflow test modules ([#2007](https://github.com/fderuiter/imednet-toolkit/issues/2007)) ([c4236be](https://github.com/fderuiter/imednet-toolkit/commit/c4236be941cb2d1281b7d3870378debee74e1b73))
* align package manifests, contributor docs, and drift validators ([#2038](https://github.com/fderuiter/imednet-toolkit/issues/2038)) ([d0fa6a5](https://github.com/fderuiter/imednet-toolkit/commit/d0fa6a51660645035f8f77607302c63ee8d30cd5))
* align sink showcases and enforce symbol-level showcase validation ([#1920](https://github.com/fderuiter/imednet-toolkit/issues/1920)) ([0536005](https://github.com/fderuiter/imednet-toolkit/commit/053600566fd550f3379edd35a3ce4d04125e2994))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* **export:** enforce idempotent incremental syncs and retain SDTM lineage ([#2068](https://github.com/fderuiter/imednet-toolkit/issues/2068)) ([29f9857](https://github.com/fderuiter/imednet-toolkit/commit/29f9857e2b5ad022a6a3c3bd6dc2ab860a0635a8))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* resolve Airflow destination connections and merge Snowflake batches ([c2a1b79](https://github.com/fderuiter/imednet-toolkit/commit/c2a1b7955b86c5c58e9339a80ffd90f3ddf94c07))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))
* **sdtm:** coalesce DM in SdtmLineageSession and enforce SDTM v1.7 guards ([#2228](https://github.com/fderuiter/imednet-toolkit/issues/2228)) ([7247ccd](https://github.com/fderuiter/imednet-toolkit/commit/7247ccd90a52f9e9edf1c644a4673ba35adf174d))
* **sdtm:** domain-scoped lineage sessions, target watermarks, and sibling-aware DM voids ([#2239](https://github.com/fderuiter/imednet-toolkit/issues/2239)) ([01d9d52](https://github.com/fderuiter/imednet-toolkit/commit/01d9d52cb8550625e8672ff57acf2ac661a6b58d))
* **sdtm:** unify core SPI domain routing, chronological sequencing, and readiness gates ([#2135](https://github.com/fderuiter/imednet-toolkit/issues/2135)) ([032feaa](https://github.com/fderuiter/imednet-toolkit/commit/032feaa24e0cbb89db038b6bdbd94b62af5ec16f))
* **sdtm:** unify SPI SDTM pipeline and standards CLI ([#2105](https://github.com/fderuiter/imednet-toolkit/issues/2105)) ([a6d0dc4](https://github.com/fderuiter/imednet-toolkit/commit/a6d0dc4294408e91dfd8e0aa7a8010335c2d4f90))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** validate SDTM sequence keys before building Neo4j Cypher ([#2028](https://github.com/fderuiter/imednet-toolkit/issues/2028)) ([758605b](https://github.com/fderuiter/imednet-toolkit/commit/758605b7ffb2c985600c2360717e402ec2a241c0))
* **security:** validate snowflake identifiers and sanitize export batch identifiers ([#1730](https://github.com/fderuiter/imednet-toolkit/issues/1730)) ([aeb8e08](https://github.com/fderuiter/imednet-toolkit/commit/aeb8e08b9ff2e9656f778f4381b074747bbf352d))
* **sinks:** centralize SPI mapping and add direct Neo4j subject-record edges ([#1949](https://github.com/fderuiter/imednet-toolkit/issues/1949)) ([2342129](https://github.com/fderuiter/imednet-toolkit/commit/234212996a823c21c47e35adb9c5bf239de32648))
* **sinks:** fix batch export schema, null subject, and non-idempotent defects ([#2142](https://github.com/fderuiter/imednet-toolkit/issues/2142)) ([aaaacaf](https://github.com/fderuiter/imednet-toolkit/commit/aaaacaf7e3b61c2bb3a7ad0cbc777ef73d254ba7))
* unify scoped SDTM, enrichment, and standards contracts ([#2186](https://github.com/fderuiter/imednet-toolkit/issues/2186)) ([564e297](https://github.com/fderuiter/imednet-toolkit/commit/564e2973cc43c4fb99b39209e55fdc1048d7acde))
* unify SDTM, naming convention, and CDISC exchange contracts ([#2205](https://github.com/fderuiter/imednet-toolkit/issues/2205)) ([321ce1e](https://github.com/fderuiter/imednet-toolkit/commit/321ce1e6018218ec175225ba5d6a27dade290ca0))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* cache SDTM lineage in stream transactions ([#2208](https://github.com/fderuiter/imednet-toolkit/issues/2208)) ([b082a63](https://github.com/fderuiter/imednet-toolkit/commit/b082a63fad9f58f4ca5316a83109b67500734045))
* **sinks:** batch SDTM composite key deletes with chunked parameterized queries ([#2277](https://github.com/fderuiter/imednet-toolkit/issues/2277)) ([d4a6ea1](https://github.com/fderuiter/imednet-toolkit/commit/d4a6ea1f1c57b0e7ec32a832444f14ed567f28cd))
* **sinks:** cache Snowflake table column schema in _SnowflakeSinkCoreMixin ([#2316](https://github.com/fderuiter/imednet-toolkit/issues/2316)) ([0282f53](https://github.com/fderuiter/imednet-toolkit/commit/0282f531a03caafd4be0399a9a313f09ca599b0d))
* **sinks:** reuse centralized mapper per batch in document and graph sinks ([#1713](https://github.com/fderuiter/imednet-toolkit/issues/1713)) ([e115c6a](https://github.com/fderuiter/imednet-toolkit/commit/e115c6a64d3a6f42a6adacfb055760988b255f7f))
* **sinks:** streamline warehouse Arrow conversion to single-pass checks ([#1952](https://github.com/fderuiter/imednet-toolkit/issues/1952)) ([40197f6](https://github.com/fderuiter/imednet-toolkit/commit/40197f6daf6e7723d2430671bff3e85ae9259cc3))
* **warehouse:** fuse batch mapping and post-processing into columnar Arrow builder ([#2320](https://github.com/fderuiter/imednet-toolkit/issues/2320)) ([938535b](https://github.com/fderuiter/imednet-toolkit/commit/938535bf4bab0ea2dd176a2e725039c5a968c5aa))
* **workflows,sinks:** memoize SQLite config store metadata and reuse sink mappers ([#2112](https://github.com/fderuiter/imednet-toolkit/issues/2112)) ([14bec22](https://github.com/fderuiter/imednet-toolkit/commit/14bec22a4df38a8f6f672656550d6455fef42c78))


### Documentation

* align guides, demos, and READMEs to current fixtures ([#2016](https://github.com/fderuiter/imednet-toolkit/issues/2016)) ([86c2aec](https://github.com/fderuiter/imednet-toolkit/commit/86c2aec01ba3cd2f1a640e23e39f53b3c019cc8b))
* curate README routes, wheel metadata, and validation gates ([#2045](https://github.com/fderuiter/imednet-toolkit/issues/2045)) ([17e94e4](https://github.com/fderuiter/imednet-toolkit/commit/17e94e4fbab0953f66dccdf4c79079947f08b7d6))
* **export:** align export guides with streaming sinks and add parity tests ([#2039](https://github.com/fderuiter/imednet-toolkit/issues/2039)) ([d58d408](https://github.com/fderuiter/imednet-toolkit/commit/d58d408d0a23dc76d949f1e8cdda7e6df179e6ed))

## [1.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v1.0.1...imednet-plugins-sinks-v1.1.0) (2026-11-23)


### Features

* centralize default PHI masking across enrichment and exports ([#1936](https://github.com/fderuiter/imednet-toolkit/issues/1936)) ([99a0bc0](https://github.com/fderuiter/imednet-toolkit/commit/99a0bc0aef9d389c48a53d1841ddb10f23516d33))
* embed CDISC SDTM transformation and standards readiness in core SPI ([#2002](https://github.com/fderuiter/imednet-toolkit/issues/2002)) ([1d7ca31](https://github.com/fderuiter/imednet-toolkit/commit/1d7ca3164a958194be9aae5e3e5746912de78112))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* merge tabular records with Snowflake schema evolution ([a596cc1](https://github.com/fderuiter/imednet-toolkit/commit/a596cc154cc426f5c3c51139139b281e0951c1ca))
* **spi:** introduce formal SPI sink_base and dynamic entry point discovery ([#1773](https://github.com/fderuiter/imednet-toolkit/issues/1773)) ([f5817de](https://github.com/fderuiter/imednet-toolkit/commit/f5817de89f43a6f0916cfb8604e1f55c7c2afca7))
* unify streaming batches and ledger checkpoints via SPI ([#1912](https://github.com/fderuiter/imednet-toolkit/issues/1912)) ([820d2b6](https://github.com/fderuiter/imednet-toolkit/commit/820d2b621ec78ff2f7b10d6ea9a62174a578d94e))


### Bug Fixes

* **airflow:** sync provider aliases and isolate dummy-Airflow test modules ([#2007](https://github.com/fderuiter/imednet-toolkit/issues/2007)) ([c4236be](https://github.com/fderuiter/imednet-toolkit/commit/c4236be941cb2d1281b7d3870378debee74e1b73))
* align sink showcases and enforce symbol-level showcase validation ([#1920](https://github.com/fderuiter/imednet-toolkit/issues/1920)) ([0536005](https://github.com/fderuiter/imednet-toolkit/commit/053600566fd550f3379edd35a3ce4d04125e2994))
* **docs:** fix examples and expand docs verification scripts ([#1945](https://github.com/fderuiter/imednet-toolkit/issues/1945)) ([78b3ad8](https://github.com/fderuiter/imednet-toolkit/commit/78b3ad859e67b930bbb396c12622914cca1d0892))
* **models:** infer contract types and synchronize Postman schemas ([#1889](https://github.com/fderuiter/imednet-toolkit/issues/1889)) ([64efe0f](https://github.com/fderuiter/imednet-toolkit/commit/64efe0f3bd62a19a86e99b56fabf7b6ead7a33a1))
* resolve Airflow destination connections and merge Snowflake batches ([c2a1b79](https://github.com/fderuiter/imednet-toolkit/commit/c2a1b7955b86c5c58e9339a80ffd90f3ddf94c07))
* **security:** mask PHI at mapper ingress via SPI ([#1911](https://github.com/fderuiter/imednet-toolkit/issues/1911)) ([432d8a5](https://github.com/fderuiter/imednet-toolkit/commit/432d8a5e3e7fe784f6143d7eae55206d770a7bd2))
* **security:** standardize PHI redaction on SensitivityRegistry ([#1923](https://github.com/fderuiter/imednet-toolkit/issues/1923)) ([cb52acc](https://github.com/fderuiter/imednet-toolkit/commit/cb52accc22789ee6f805bc8f8d6cc1f2c9379dad))
* **security:** validate SDTM sequence keys before building Neo4j Cypher ([#2028](https://github.com/fderuiter/imednet-toolkit/issues/2028)) ([758605b](https://github.com/fderuiter/imednet-toolkit/commit/758605b7ffb2c985600c2360717e402ec2a241c0))
* **sinks:** centralize SPI mapping and add direct Neo4j subject-record edges ([#1949](https://github.com/fderuiter/imednet-toolkit/issues/1949)) ([2342129](https://github.com/fderuiter/imednet-toolkit/commit/234212996a823c21c47e35adb9c5bf239de32648))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
* **sinks:** streamline warehouse Arrow conversion to single-pass checks ([#1952](https://github.com/fderuiter/imednet-toolkit/issues/1952)) ([40197f6](https://github.com/fderuiter/imednet-toolkit/commit/40197f6daf6e7723d2430671bff3e85ae9259cc3))


### Documentation

* align guides, demos, and READMEs to current fixtures ([#2016](https://github.com/fderuiter/imednet-toolkit/issues/2016)) ([86c2aec](https://github.com/fderuiter/imednet-toolkit/commit/86c2aec01ba3cd2f1a640e23e39f53b3c019cc8b))

## [1.0.1](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v1.0.0...imednet-plugins-sinks-v1.0.1) (2026-11-16)


### Bug Fixes

* **airflow:** restore export delegation and core 1.x installation ([#1709](https://github.com/fderuiter/imednet-toolkit/issues/1709)) ([1d17233](https://github.com/fderuiter/imednet-toolkit/commit/1d172334ae24553d69b8941d9fc0fa13a02d19d9))
* resolve explicit authentication without placeholder credentials ([#1749](https://github.com/fderuiter/imednet-toolkit/issues/1749)) ([154e593](https://github.com/fderuiter/imednet-toolkit/commit/154e593c141b96e1233f072e7d9f4a9ee5ceee0d))
* **retries:** enforce pagination ownership and configured sink attempts ([#1710](https://github.com/fderuiter/imednet-toolkit/issues/1710)) ([ac185b2](https://github.com/fderuiter/imednet-toolkit/commit/ac185b275ee9055e46f9e62f0650a1c720ae99a5))
* **security:** validate snowflake identifiers and sanitize export batch identifiers ([#1730](https://github.com/fderuiter/imednet-toolkit/issues/1730)) ([aeb8e08](https://github.com/fderuiter/imednet-toolkit/commit/aeb8e08b9ff2e9656f778f4381b074747bbf352d))


### Performance Improvements

* **sinks:** reuse centralized mapper per batch in document and graph sinks ([#1713](https://github.com/fderuiter/imednet-toolkit/issues/1713)) ([e115c6a](https://github.com/fderuiter/imednet-toolkit/commit/e115c6a64d3a6f42a6adacfb055760988b255f7f))

## [1.0.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v0.2.0...imednet-plugins-sinks-v1.0.0) (2026-11-15)


### ⚠ BREAKING CHANGES

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702))

### Bug Fixes

* retire scheduled smoke tests and harden validation ([#1702](https://github.com/fderuiter/imednet-toolkit/issues/1702)) ([a46cce8](https://github.com/fderuiter/imednet-toolkit/commit/a46cce8759edd1fe4035cdf3075a441d8fe1b8a6))

## [0.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-plugins-sinks-v0.1.0...imednet-plugins-sinks-v0.2.0) (2026-09-10)


### Features

* decouple database sinks into unified plugins package ([47850f2](https://github.com/fderuiter/imednet-toolkit/commit/47850f20d696ea3840dcc3aaa00585a9ceef98e4))
* enforce documentation presence for all workspace packages ([#1431](https://github.com/fderuiter/imednet-toolkit/issues/1431)) ([9e45d79](https://github.com/fderuiter/imednet-toolkit/commit/9e45d796714e24724ff6a35c85e92cc6602cea32))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef8d1eb](https://github.com/fderuiter/imednet-toolkit/commit/ef8d1ebf948865d456ccd46b71b0439d5bd88b90))
* Enhanced JobPoller with progress callbacks and concurrent polling ([ef6fcea](https://github.com/fderuiter/imednet-toolkit/commit/ef6fceabd5acfa823321c54852a0dea64e61778d))
* implement platform shared db connection, unified sink template, and UI component gallery ([ff99calf](https://github.com/fderuiter/imednet-toolkit/commit/ff99caf7ffeda68aa8bd8f8bc494b1e3cb9eb7b5))
* implement protocol-validated direct SDK registration ([63ea455](https://github.com/fderuiter/imednet-toolkit/commit/63ea455b59405c77e24ee15d31a2affdf4fdd236))
* migrate sinks to centralized mapper with enrichment engine ([bdaeadb](https://github.com/fderuiter/imednet-toolkit/commit/bdaeadb6dce7ce48fda3dc41e775bd51c2c2416e))
* support dynamic environment-specific routing and schema migration ([#1427](https://github.com/fderuiter/imednet-toolkit/issues/1427)) ([72180a3](https://github.com/fderuiter/imednet-toolkit/commit/72180a3d58d188b44f96e9e231eaa1ee9c06643a))


### Bug Fixes

* address upstream API drift for clinical studies and dynamic models ([c9c15e2](https://github.com/fderuiter/imednet-toolkit/commit/c9c15e264255f46793fb1e178c982d9737e043a6))
* bypass respx_mock guard in live test suite via path-based detection ([73d85de](https://github.com/fderuiter/imednet-toolkit/commit/73d85de20125d15e948151a15b4d2900bf1b00db))
* **ci:** resolve Quality & Security failures for plugins-sinks ([6ddcc48](https://github.com/fderuiter/imednet-toolkit/commit/6ddcc486438982cc6b8b2f3616b774ffbdc02cf4))
* **docs:** update export destination code snippets for typed configuration ([0e0934b](https://github.com/fderuiter/imednet-toolkit/commit/0e0934b480c919db3ebf9d70e80fea335844dcc6))
* monorepo F401 and F841 automated cleanup ([049ce38](https://github.com/fderuiter/imednet-toolkit/commit/049ce38e492c29dc6f4d4dfd64fdc7476cb89914))
* resolve ruff formatting, missing docstrings, and pin numpy to fix mypy failures in CI ([9166e51](https://github.com/fderuiter/imednet-toolkit/commit/9166e51751898090949849c2dae56a6e78b623f9))
* **sinks:** Update auth type hint default to valid tuple in Neo4j config ([fc44105](https://github.com/fderuiter/imednet-toolkit/commit/fc44105a02b523eb438950cc1102713d1079f4e7))


### Documentation

* add comprehensive self-contained READMEs for Airflow provider, Sinks plugin, and Workflows plugin ([452066a](https://github.com/fderuiter/imednet-toolkit/commit/452066a973b1d74c2a71fbbdd4a854da27b0b96b))
* enforce strict docstring governance and fix sphinx warnings ([34ae046](https://github.com/fderuiter/imednet-toolkit/commit/34ae046911e03b978eb5c237508d5241bd4ab3d8))
* integrate Sinks package and fix workflow guides ([dda2490](https://github.com/fderuiter/imednet-toolkit/commit/dda249030b73741879db6687057d97ac73ccffe7))
* mirror physical package structure in API reference ([8e5d2db](https://github.com/fderuiter/imednet-toolkit/commit/8e5d2db33c8765185de787a26bdf8466d5f2a880))
* unified markdown-to-docs SSOT ([e7e84fc](https://github.com/fderuiter/imednet-toolkit/commit/e7e84fc5261c72014e93508d4083b7ff129d7b23))

## Changelog

All notable changes to this project will be documented in this file.
