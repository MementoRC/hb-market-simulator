# Changelog

## [0.3.4](https://github.com/MementoRC/hb-market-simulator/compare/v0.3.3...v0.3.4) (2026-12-17)


### Features

* **replay:** tape adapter, order-book diff loading, event-driven ns clock ([#92](https://github.com/MementoRC/hb-market-simulator/issues/92)) ([440e211](https://github.com/MementoRC/hb-market-simulator/commit/440e2110079e7eb70ed1ba0f57875d31a70b2883))


### Bug Fixes

* **ci:** bootstrap the release tag on first promotion ([#107](https://github.com/MementoRC/hb-market-simulator/issues/107)) ([1daf680](https://github.com/MementoRC/hb-market-simulator/commit/1daf680a0d63568730352fb739e2dcfe7b2d0df2))
* **ci:** harden promotion tagging and move Branch Policy to its own workflow ([#103](https://github.com/MementoRC/hb-market-simulator/issues/103)) ([9844fc8](https://github.com/MementoRC/hb-market-simulator/commit/9844fc8b3eabebf7b5c91f58712cd2108d93fbab))

## [0.3.3](https://github.com/MementoRC/hb-market-simulator/compare/v0.3.2...v0.3.3) (2026-12-04)


### Features

* **fees:** per-venue tiered fee presets (Kraken first) + is_maker override ([#90](https://github.com/MementoRC/hb-market-simulator/issues/90)) ([bd3d806](https://github.com/MementoRC/hb-market-simulator/commit/bd3d806034f6a13b9fcf390fa66cd8037c426679))
* **matching:** trade-tape-driven TradeThroughFillEngine (no fill on touch) ([#89](https://github.com/MementoRC/hb-market-simulator/issues/89)) ([600078b](https://github.com/MementoRC/hb-market-simulator/commit/600078bfdd0d16fa0c783028ffadf1362c301fce))


### Bug Fixes

* **ci:** fail-closed release tagging on main (sync with hb-market-data[#78](https://github.com/MementoRC/hb-market-simulator/issues/78)) ([#95](https://github.com/MementoRC/hb-market-simulator/issues/95)) ([f309197](https://github.com/MementoRC/hb-market-simulator/commit/f309197c783f2c3befd8883b95eddba1bf581ba4))
* **ci:** tag releases on main via gh release create ([#93](https://github.com/MementoRC/hb-market-simulator/issues/93)) ([3b47c34](https://github.com/MementoRC/hb-market-simulator/commit/3b47c34816dfac7f358e3fd22c7ac43dbd8e81ba))
