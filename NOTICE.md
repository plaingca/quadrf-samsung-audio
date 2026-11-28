# Licensing and source provenance

This project is the QuadRF application extracted from the Samsung wireless audio research decoder by plaingca. The source snapshot for the initial standalone release was commit `f5d04257bf15c889369f42f009c1207b5d13950c` of `plaingca/samsung-wireless-audio`. The original decoder tooling was extracted from the working tree of [plaingca/rtl8922-sdr](https://github.com/plaingca/rtl8922-sdr) on October 17, 2026, with upstream HEAD `b41386bf3641efb05b93b38be9cb684805ee39c3` as a context reference.

Project code and documentation are licensed under GPL-2.0-only. The full license is in [LICENSE](LICENSE). Existing SPDX notices are preserved. The standalone package groups the existing pulse-shaping and preamble helpers in `modem.py` and keeps live sample interpolation with the shared reconstruction code. The beam direction model uses geometry and nominal boresight offsets from the [ScaleRF QuadRF examples](https://github.com/ScaleRF/QuadRF).

Samsung and HW-Q990F identify the investigated soundbar. QuadRF identifies the receiver platform made by ScaleRF. This is an independent community project. The board operating system and vendor drivers are supplied separately by their respective maintainers.
