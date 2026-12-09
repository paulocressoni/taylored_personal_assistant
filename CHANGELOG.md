# Changelog

## [0.6.0](https://github.com/paulocressoni/taylored_personal_assistant/compare/v0.5.0...v0.6.0) (2026-12-09)


### Features

* **graph:** collapse routing into one tool-using assistant ([#58](https://github.com/paulocressoni/taylored_personal_assistant/issues/58)) ([81cc23b](https://github.com/paulocressoni/taylored_personal_assistant/commit/81cc23bd3c10e63dce07baab1d862aa5014ffb8e))
* **voice:** instrument voice sessions and harden the satellite transport ([#60](https://github.com/paulocressoni/taylored_personal_assistant/issues/60)) ([5ec383e](https://github.com/paulocressoni/taylored_personal_assistant/commit/5ec383ed8e68bef356d822ed037a446e54737582))

## [0.5.0](https://github.com/paulocressoni/taylored_personal_assistant/compare/v0.4.0...v0.5.0) (2026-11-13)


### Features

* **firmware:** satellite firmware v1 — wireless audio transport (D1.3) ([#50](https://github.com/paulocressoni/taylored_personal_assistant/issues/50)) ([5b49d47](https://github.com/paulocressoni/taylored_personal_assistant/commit/5b49d47b78db9d2606fa5c4ea21933d2fb462628))
* **voice:** add a server-side wake word ("Hey Jarvis", openWakeWord) and the soak report that measures it ([#53](https://github.com/paulocressoni/taylored_personal_assistant/issues/53)) ([4c605cf](https://github.com/paulocressoni/taylored_personal_assistant/commit/4c605cf29daf0271eb035835e37ea2b7b3405579))
* **voice:** add a server-side wake word and the soak report that measures it ([4c605cf](https://github.com/paulocressoni/taylored_personal_assistant/commit/4c605cf29daf0271eb035835e37ea2b7b3405579))


### Bug Fixes

* **frontend:** install the libxslt security release in the runtime image ([#56](https://github.com/paulocressoni/taylored_personal_assistant/issues/56)) ([2d1b990](https://github.com/paulocressoni/taylored_personal_assistant/commit/2d1b99007ed13d608c1e2ea2c51d57727511bc92))
* **voice:** report the secure-context requirement and document the first prod run ([#45](https://github.com/paulocressoni/taylored_personal_assistant/issues/45)) ([8f59940](https://github.com/paulocressoni/taylored_personal_assistant/commit/8f59940077a40b1dbbcfcb99cc788d3be208426b))
* **voice:** treat a vanished client as a normal session end ([#54](https://github.com/paulocressoni/taylored_personal_assistant/issues/54)) ([fc0971e](https://github.com/paulocressoni/taylored_personal_assistant/commit/fc0971ebc266612866bcad4daac389d80f9f8719))


### Documentation

* make the setup guide followable on a fresh, cross-platform machine ([#52](https://github.com/paulocressoni/taylored_personal_assistant/issues/52)) ([08f1ed8](https://github.com/paulocressoni/taylored_personal_assistant/commit/08f1ed87d1243afc52470da0aefcaa3b991c89bc))

## [0.4.0](https://github.com/paulocressoni/taylored_personal_assistant/compare/v0.3.1...v0.4.0) (2026-10-23)


### Features

* **observability:** give STT and TTS their own spans in the voice turn waterfall ([#38](https://github.com/paulocressoni/taylored_personal_assistant/issues/38)) ([929b049](https://github.com/paulocressoni/taylored_personal_assistant/commit/929b04969726956c113484d712b93a07bd9eb3fa))
* **voice:** add the spoken voice pipeline (M29) ([#29](https://github.com/paulocressoni/taylored_personal_assistant/issues/29)) ([a48bcbc](https://github.com/paulocressoni/taylored_personal_assistant/commit/a48bcbc2553c3e3c29480ae555d54c6433359051))


### Bug Fixes

* **deps:** close the certifi and nginx base-image CVEs from Trivy ([#43](https://github.com/paulocressoni/taylored_personal_assistant/issues/43)) ([4c8d987](https://github.com/paulocressoni/taylored_personal_assistant/commit/4c8d9873aec808733b151a65247b34e691420058))
* **observability:** show the turn's question, answer and outcome on every trace ([#34](https://github.com/paulocressoni/taylored_personal_assistant/issues/34)) ([0659efd](https://github.com/paulocressoni/taylored_personal_assistant/commit/0659efdfa76812fe3bf5fc34613e96bc21fad92d))
* **voice:** close the turn a barge-in interrupts ([#36](https://github.com/paulocressoni/taylored_personal_assistant/issues/36)) ([1169f31](https://github.com/paulocressoni/taylored_personal_assistant/commit/1169f31f47693f533d54b4177a9e6c84d16d5c23))


### Performance Improvements

* **voice:** speak the first chunk at a clause break ([#37](https://github.com/paulocressoni/taylored_personal_assistant/issues/37)) ([e819e0a](https://github.com/paulocressoni/taylored_personal_assistant/commit/e819e0a5fc84ec8e833237449e4913cb3fb1826c))


### Documentation

* **deploy:** describe host requirements instead of a specific machine ([#42](https://github.com/paulocressoni/taylored_personal_assistant/issues/42)) ([a19d9d9](https://github.com/paulocressoni/taylored_personal_assistant/commit/a19d9d9e03939eff22734c3e119ad88bec5c00b8))
* **observability:** match the voice latency docs and panels to the code ([#39](https://github.com/paulocressoni/taylored_personal_assistant/issues/39)) ([847b9da](https://github.com/paulocressoni/taylored_personal_assistant/commit/847b9da972a34e8796d21333c05a30ac376a872b))

## [0.3.1](https://github.com/paulocressoni/taylored_personal_assistant/compare/v0.3.0...v0.3.1) (2026-09-26)


### Bug Fixes

* **docker-publish:** grant the SBOM step the permissions to attach release assets ([#27](https://github.com/paulocressoni/taylored_personal_assistant/issues/27)) ([df937f5](https://github.com/paulocressoni/taylored_personal_assistant/commit/df937f5764c2049eb3040c663ffa8761a94ff8b0))

## [0.3.0](https://github.com/paulocressoni/taylored_personal_assistant/compare/v0.2.0...v0.3.0) (2026-09-26)


### Features

* **m28:** langfuse production observability + encrypted backups ([#25](https://github.com/paulocressoni/taylored_personal_assistant/issues/25)) ([08a2706](https://github.com/paulocressoni/taylored_personal_assistant/commit/08a270681d216ffc9e5b83437f2b935395fdf7c8))


### Documentation

* add the profile to the dev down examples and to the backup runbook's stop/start, where a profile-less stop leaves Langfuse's Postgres, ClickHouse, MinIO and Redis writing during a restore - the torn restore that step exists to prevent. The 'network still in use' section now names the missing profile as the usual cause instead of filing it as a Compose quirk. ([08a2706](https://github.com/paulocressoni/taylored_personal_assistant/commit/08a270681d216ffc9e5b83437f2b935395fdf7c8))
