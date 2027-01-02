# Changelog

## [1.3.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-tui-v1.2.0...imednet-tui-v1.3.0) (2027-01-02)


### Features

* **tui:** add interactive encrypted vault unlock with background decryption ([#2589](https://github.com/fderuiter/imednet-toolkit/issues/2589)) ([9d66ae5](https://github.com/fderuiter/imednet-toolkit/commit/9d66ae564b24575eda86900ef3b70f3bd39561ef))
* **veeva:** add profile-scoped Veeva credential store and auth CLI ([#2593](https://github.com/fderuiter/imednet-toolkit/issues/2593)) ([cc224e3](https://github.com/fderuiter/imednet-toolkit/commit/cc224e32b0f668092f1b44af96de901bd636b6aa))
* **workflows:** add experimental Veeva Vault connector ([#2541](https://github.com/fderuiter/imednet-toolkit/issues/2541)) ([17b6c37](https://github.com/fderuiter/imednet-toolkit/commit/17b6c37fa321a582bc116faa7721d82a41e689b4))
* **workflows:** inspect a Vault's setup and match it to a Study ([#2572](https://github.com/fderuiter/imednet-toolkit/issues/2572)) ([7f5a5da](https://github.com/fderuiter/imednet-toolkit/commit/7f5a5dad18acca63052111eef17193d6d1637048))


### Bug Fixes

* **cli:** align resolve_profile_config precedence and oidc_leeway with load_config ([#2543](https://github.com/fderuiter/imednet-toolkit/issues/2543)) ([b31456b](https://github.com/fderuiter/imednet-toolkit/commit/b31456b8aa30339bd0cfc77e45a2e982151721cc))
* **profiles:** unify study key fallback under a profile-aware resolver ([#2542](https://github.com/fderuiter/imednet-toolkit/issues/2542)) ([4e4957e](https://github.com/fderuiter/imednet-toolkit/commit/4e4957e8b772048dc4992e0a801121a938eb4ad9))


### Performance Improvements

* **workflows:** parallelize Veeva fetches and reuse metadata caches ([#2601](https://github.com/fderuiter/imednet-toolkit/issues/2601)) ([5faa564](https://github.com/fderuiter/imednet-toolkit/commit/5faa5642d1b4d1c0b3804ac5518e2ed15a5707f4))

## [1.2.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-tui-v1.1.1...imednet-tui-v1.2.0) (2026-12-19)


### Features

* **profiles:** unify CLI and TUI profiles on config.toml with legacy fallback ([#2449](https://github.com/fderuiter/imednet-toolkit/issues/2449)) ([e67e4ba](https://github.com/fderuiter/imednet-toolkit/commit/e67e4ba440dae2db30d150932baff5f61d042d07))
* **tui:** add profile-aware SDK rebind, switcher modal, and shared session state ([#2407](https://github.com/fderuiter/imednet-toolkit/issues/2407)) ([b571623](https://github.com/fderuiter/imednet-toolkit/commit/b5716234a787dd43e1b12652f4a683542bab583c))


### Bug Fixes

* **cli:** isolate profile credential resolution and dynamic secret redaction ([#2414](https://github.com/fderuiter/imednet-toolkit/issues/2414)) ([1486c49](https://github.com/fderuiter/imednet-toolkit/commit/1486c49311ad70887189729677ef698586249eff))
* **profiles:** add profile-scoped CredentialStore fallback to resolve_profile_config ([#2487](https://github.com/fderuiter/imednet-toolkit/issues/2487)) ([c707afa](https://github.com/fderuiter/imednet-toolkit/commit/c707afacaae5fc70af0fc9d1fce683d8c8d38ebb))
* **tui:** gate command palette over modals and fix Studies search placeholder ([#2450](https://github.com/fderuiter/imednet-toolkit/issues/2450)) ([12cf20c](https://github.com/fderuiter/imednet-toolkit/commit/12cf20c3b79dc06ca21326c5e40829e8710e9c48))

## [1.1.1](https://github.com/fderuiter/imednet-toolkit/compare/imednet-tui-v1.1.0...imednet-tui-v1.1.1) (2026-12-14)


### Bug Fixes

* default wrapper resolve_results to None and wire policy in pollers ([#2386](https://github.com/fderuiter/imednet-toolkit/issues/2386)) ([e259b02](https://github.com/fderuiter/imednet-toolkit/commit/e259b02de82792a6dafba32cf319f40eba98300c))
* **export:** use canonical facade methods in async tabular exporters ([#2353](https://github.com/fderuiter/imednet-toolkit/issues/2353)) ([83e545c](https://github.com/fderuiter/imednet-toolkit/commit/83e545c1af94ff142dafb009619858db44eeadd1))

## [1.1.0](https://github.com/fderuiter/imednet-toolkit/compare/imednet-tui-v1.0.0...imednet-tui-v1.1.0) (2026-12-13)


### Features

* add CLI server filters and bounded fetches ([#1887](https://github.com/fderuiter/imednet-toolkit/issues/1887)) ([4a9f24b](https://github.com/fderuiter/imednet-toolkit/commit/4a9f24b2cdd37059e95ac229da878537506ec9d1))
* **cli:** add modular terminal interface plugin with dynamic discovery ([#1842](https://github.com/fderuiter/imednet-toolkit/issues/1842)) ([e4d5070](https://github.com/fderuiter/imednet-toolkit/commit/e4d50708f828befc900e0d4be35141d2dbd878e7))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* **security:** unify terminal PHI masking and secure CLI sink secret inputs ([#2255](https://github.com/fderuiter/imednet-toolkit/issues/2255)) ([740d23e](https://github.com/fderuiter/imednet-toolkit/commit/740d23e5b030a4aab8806842022fe5b4e378c39c))
* **tui:** add command palette, server-backed lookup, pane jumps, and help modal ([#2349](https://github.com/fderuiter/imednet-toolkit/issues/2349)) ([34711f0](https://github.com/fderuiter/imednet-toolkit/commit/34711f046071d38124157eecd15a8a339a7a9020))
* **tui:** add inline job detail pane and default PHI masking ([#2034](https://github.com/fderuiter/imednet-toolkit/issues/2034)) ([059cc10](https://github.com/fderuiter/imednet-toolkit/commit/059cc1022a32717558d79cff9b8b7bf1ae2ba694))
* **tui:** add inline job table and per-study batch tracking ([#1919](https://github.com/fderuiter/imednet-toolkit/issues/1919)) ([67603dc](https://github.com/fderuiter/imednet-toolkit/commit/67603dc5cf6284238d2e7ca8137b5be916451fac))
* **tui:** add stateful pane placeholders, filter badges, subject keys, and error logging ([#2246](https://github.com/fderuiter/imednet-toolkit/issues/2246)) ([e03f160](https://github.com/fderuiter/imednet-toolkit/commit/e03f1609c62b40f1cc34532b542e0fc0873cd794))
* **tui:** bounded concurrent job polling with asyncio gather and semaphore ([#1874](https://github.com/fderuiter/imednet-toolkit/issues/1874)) ([0ced5cb](https://github.com/fderuiter/imednet-toolkit/commit/0ced5cbe6765616286b891b70f5028d30cf5825c))
* unify async-first core engine and native async database sinks ([#2190](https://github.com/fderuiter/imednet-toolkit/issues/2190)) ([906c493](https://github.com/fderuiter/imednet-toolkit/commit/906c493a9f840a21690f5b6149541e675b8a4bf0))
* **validation:** enforce structured hard-error blocking in quality gate ([#2332](https://github.com/fderuiter/imednet-toolkit/issues/2332)) ([2bd069e](https://github.com/fderuiter/imednet-toolkit/commit/2bd069eb6cbb499302406e2d8aa95ffbad6c9692))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))


### Bug Fixes

* align package manifests, contributor docs, and drift validators ([#2038](https://github.com/fderuiter/imednet-toolkit/issues/2038)) ([d0fa6a5](https://github.com/fderuiter/imednet-toolkit/commit/d0fa6a51660645035f8f77607302c63ee8d30cd5))
* **cli,tui:** unify TTY policy, contrast badges, and TUI layout ([#1994](https://github.com/fderuiter/imednet-toolkit/issues/1994)) ([a1afe02](https://github.com/fderuiter/imednet-toolkit/commit/a1afe024e6441143c33dae3ba1bee7a6c2d28a09))
* **contracts:** purify Postman contracts and enforce upstream schemas ([#2074](https://github.com/fderuiter/imednet-toolkit/issues/2074)) ([51fa1aa](https://github.com/fderuiter/imednet-toolkit/commit/51fa1aa8a0d137528a0695a28fbe2dd5ac030e62))
* generate Pyodide wheel manifest and enforce release parity ([#2113](https://github.com/fderuiter/imednet-toolkit/issues/2113)) ([c642566](https://github.com/fderuiter/imednet-toolkit/commit/c6425662ef629f9d7cdf22b431249451a471e5ef))
* selectively resolve job resultUrl diagnostics across TUI, CLI, and UAT ([#2224](https://github.com/fderuiter/imednet-toolkit/issues/2224)) ([73d3f8e](https://github.com/fderuiter/imednet-toolkit/commit/73d3f8ea1c97cb5da30e784c3798e738ca0d2561))
* **simulation:** synthesize study-coherent fixtures and isolate jobs per study ([#2041](https://github.com/fderuiter/imednet-toolkit/issues/2041)) ([1d1d8e6](https://github.com/fderuiter/imednet-toolkit/commit/1d1d8e6e97f96ab15ad05ce151dbb2e102d84172))
* **tui:** add focusable split job pane and unify core PHI sanitizer ([#2119](https://github.com/fderuiter/imednet-toolkit/issues/2119)) ([7ec8a03](https://github.com/fderuiter/imednet-toolkit/commit/7ec8a03b549398cd31e642be15780731ca148ff8))
* **tui:** add TTY stream guard and diagnostic for headless runs ([#1864](https://github.com/fderuiter/imednet-toolkit/issues/1864)) ([66ead99](https://github.com/fderuiter/imednet-toolkit/commit/66ead9915b81b1a3e4e6e19d8218b80fd404edb5))
* **tui:** fix selection events, sanitized IDs, controls, and SDK loading ([f413e15](https://github.com/fderuiter/imednet-toolkit/commit/f413e15a9cf21154340852ea9c06ed4f38f1015b))
* **tui:** fix Space selection, batch focus, refresh state, and unmasked PHI chrome ([#2280](https://github.com/fderuiter/imednet-toolkit/issues/2280)) ([9d58376](https://github.com/fderuiter/imednet-toolkit/commit/9d58376de982e0a104beb08305f861f61cad0535))
* **tui:** harden job polling, resultUrl counts, and log redaction ([#1974](https://github.com/fderuiter/imednet-toolkit/issues/1974)) ([ab7f8d0](https://github.com/fderuiter/imednet-toolkit/commit/ab7f8d0d20b96c3dea8dc37f9646fe3999ba3d92))
* **tui:** harden literal text rendering, study switches, and Escape navigation ([#1953](https://github.com/fderuiter/imednet-toolkit/issues/1953)) ([1fded07](https://github.com/fderuiter/imednet-toolkit/commit/1fded071997dbc752caae4dea36729ee96d1971f))
* **tui:** mask selected site_id in chrome and logs ([#2291](https://github.com/fderuiter/imednet-toolkit/issues/2291)) ([640a446](https://github.com/fderuiter/imednet-toolkit/commit/640a446751a91aacd54051ac4e17ebe99fe37fd5))
* **tui:** prevent cross-thread logging deadlock and align install guidance ([#2245](https://github.com/fderuiter/imednet-toolkit/issues/2245)) ([a483c33](https://github.com/fderuiter/imednet-toolkit/commit/a483c33da3d47945b778de75f32868b5e8080dda))
* **tui:** responsive CSS reflow, theme-aware focus, and state coordination ([#2299](https://github.com/fderuiter/imednet-toolkit/issues/2299)) ([80061b0](https://github.com/fderuiter/imednet-toolkit/commit/80061b082e03f118a7a3b65cbb7e7fb06a7ace71))
* **tui:** restore theme contrast, focus cues, and panel layout ([#2251](https://github.com/fderuiter/imednet-toolkit/issues/2251)) ([8684004](https://github.com/fderuiter/imednet-toolkit/commit/868400478ff6590da11071cafe78b051ea3874b0))
* **tui:** stabilize bottom pane with responsive compact grid ([#1938](https://github.com/fderuiter/imednet-toolkit/issues/1938)) ([0f1acf2](https://github.com/fderuiter/imednet-toolkit/commit/0f1acf2c1c76ff96416e657011ed3810864a4bd3))
* **tui:** use non-terminal POLL_ERROR state for initial transient poll errors ([#2279](https://github.com/fderuiter/imednet-toolkit/issues/2279)) ([c3064cd](https://github.com/fderuiter/imednet-toolkit/commit/c3064cd632d9eca04b94bffd6c8667138780d899))
* unify batch result normalization and study-scoped PHI masking ([#2238](https://github.com/fderuiter/imednet-toolkit/issues/2238)) ([0cef0d7](https://github.com/fderuiter/imednet-toolkit/commit/0cef0d72921c4d938db58e455986b877b26d3996))
* unify write normalization, job polling, and SPI contracts ([#2064](https://github.com/fderuiter/imednet-toolkit/issues/2064)) ([8ea23fb](https://github.com/fderuiter/imednet-toolkit/commit/8ea23fb8806d8168a93705b09027ef53fa181334))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))


### Documentation

* curate README routes, wheel metadata, and validation gates ([#2045](https://github.com/fderuiter/imednet-toolkit/issues/2045)) ([17e94e4](https://github.com/fderuiter/imednet-toolkit/commit/17e94e4fbab0953f66dccdf4c79079947f08b7d6))
* **export:** align export guides with streaming sinks and add parity tests ([#2039](https://github.com/fderuiter/imednet-toolkit/issues/2039)) ([d58d408](https://github.com/fderuiter/imednet-toolkit/commit/d58d408d0a23dc76d949f1e8cdda7e6df179e6ed))

## 1.0.0 (2026-11-23)


### Features

* Initial release of `imednet-tui` modular terminal interface plugin.
* Dynamic CLI discovery via `imednet.cli_plugins` entry points.
* Interactive study, site, subject, and job exploration views with keyboard navigation.
* High contrast accessibility mode with `IMEDNET_HIGH_CONTRAST` support.
* Zero local credential storage in compliance with ADR 0005.
* add CLI server filters and bounded fetches ([#1887](https://github.com/fderuiter/imednet-toolkit/issues/1887)) ([4a9f24b](https://github.com/fderuiter/imednet-toolkit/commit/4a9f24b2cdd37059e95ac229da878537506ec9d1))
* **cli:** add modular terminal interface plugin with dynamic discovery ([#1842](https://github.com/fderuiter/imednet-toolkit/issues/1842)) ([e4d5070](https://github.com/fderuiter/imednet-toolkit/commit/e4d50708f828befc900e0d4be35141d2dbd878e7))
* **cli:** expose shared CLI helpers in SPI ([#1998](https://github.com/fderuiter/imednet-toolkit/issues/1998)) ([b52e79b](https://github.com/fderuiter/imednet-toolkit/commit/b52e79ba6ac80e8562b5b77c930eda9be372cb6f))
* enforce mode-safe plugin protocols and static types ([#2000](https://github.com/fderuiter/imednet-toolkit/issues/2000)) ([5c46bfa](https://github.com/fderuiter/imednet-toolkit/commit/5c46bfaf7f321e7026f5d6fbabfcec5acee2e954))
* **tui:** add inline job detail pane and default PHI masking ([#2034](https://github.com/fderuiter/imednet-toolkit/issues/2034)) ([059cc10](https://github.com/fderuiter/imednet-toolkit/commit/059cc1022a32717558d79cff9b8b7bf1ae2ba694))
* **tui:** add inline job table and per-study batch tracking ([#1919](https://github.com/fderuiter/imednet-toolkit/issues/1919)) ([67603dc](https://github.com/fderuiter/imednet-toolkit/commit/67603dc5cf6284238d2e7ca8137b5be916451fac))
* **tui:** bounded concurrent job polling with asyncio gather and semaphore ([#1874](https://github.com/fderuiter/imednet-toolkit/issues/1874)) ([0ced5cb](https://github.com/fderuiter/imednet-toolkit/commit/0ced5cbe6765616286b891b70f5028d30cf5825c))
* **workflows:** promote SPI write helpers for stateful UAT runs ([#2048](https://github.com/fderuiter/imednet-toolkit/issues/2048)) ([bf7c020](https://github.com/fderuiter/imednet-toolkit/commit/bf7c020f3d3efec061d5adfbd89b1fec9b01c4e3))


### Bug Fixes

* **cli,tui:** unify TTY policy, contrast badges, and TUI layout ([#1994](https://github.com/fderuiter/imednet-toolkit/issues/1994)) ([a1afe02](https://github.com/fderuiter/imednet-toolkit/commit/a1afe024e6441143c33dae3ba1bee7a6c2d28a09))
* **tui:** add TTY stream guard and diagnostic for headless runs ([#1864](https://github.com/fderuiter/imednet-toolkit/issues/1864)) ([66ead99](https://github.com/fderuiter/imednet-toolkit/commit/66ead9915b81b1a3e4e6e19d8218b80fd404edb5))
* **tui:** fix selection events, sanitized IDs, controls, and SDK loading ([f413e15](https://github.com/fderuiter/imednet-toolkit/commit/f413e15a9cf21154340852ea9c06ed4f38f1015b))
* **tui:** harden job polling, resultUrl counts, and log redaction ([#1974](https://github.com/fderuiter/imednet-toolkit/issues/1974)) ([ab7f8d0](https://github.com/fderuiter/imednet-toolkit/commit/ab7f8d0d20b96c3dea8dc37f9646fe3999ba3d92))
* **tui:** harden literal text rendering, study switches, and Escape navigation ([#1953](https://github.com/fderuiter/imednet-toolkit/issues/1953)) ([1fded07](https://github.com/fderuiter/imednet-toolkit/commit/1fded071997dbc752caae4dea36729ee96d1971f))
* **tui:** stabilize bottom pane with responsive compact grid ([#1938](https://github.com/fderuiter/imednet-toolkit/issues/1938)) ([0f1acf2](https://github.com/fderuiter/imednet-toolkit/commit/0f1acf2c1c76ff96416e657011ed3810864a4bd3))


### Performance Improvements

* adopt lazy package barrels and deferred imports ([#2013](https://github.com/fderuiter/imednet-toolkit/issues/2013)) ([733cfe7](https://github.com/fderuiter/imednet-toolkit/commit/733cfe736f52423a02fe5577936e4012dad96884))
