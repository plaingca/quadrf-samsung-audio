# Inside the HW-Q990F speaker link

Open **Samsung Audio**, tap **Listen live** or **Capture clip**, and scroll to **On-air protocol**. The panel counts checked master and short reply headers. A body-free master still provides a timing reference. Expand **What do the header bits predict?** to compare the bits with independent observations of RF timing and decoded audio rows.

## Reading an exchange

The protocol panel starts collapsed. For antenna aiming, the signal readings sit directly below playback.

| Event | What the receiver measures |
| --- | --- |
| Master | A 184-bit checked header. Six information bits give the block count per branch. A zero count is a body-free exchange. |
| Early or late reply | A 224-bit checked header on the same RF channel. Two previously observed windows are centered at 3,960.5 and 4,061.5 µs after the master. Either window can appear in the counters. |
| Next master | About 4.520 ms after the first master, on the other RF channel. This closes the interval and lets the receiver score its replies. |

Time is measured from recovered frame starts on the nominal 20 MS/s sample clock. The inspector requires two adjacent, alternating-channel masters within 90.4 µs of the nominal period. Each same-channel reply must fall within 5 µs of a window center. The displayed delays are **measured means** of the qualifying observations. Replies awaiting a closing master, out-of-window replies, and replies near a missing master contribute to the unlinked count. A discontinuity clears the pending interval. Counts accumulate for one listening session or clip.

## Protected header fields

Bit numbers start at zero at the most significant information bit. The interval notation `[a,b)` includes bit `a` and stops before bit `b`. Both header lengths include a further 60 check bits. All comparisons happen after the decoder accepts the header.

| Header | Field | Interpretation used in the inspector |
| --- | --- | --- |
| Master | Bit 26 and `[44,46)` | An observed three-bit profile, displayed as e.g. `0/01`. Only one HW-Q990F has been tested. The transmitter identity and any addressing meaning remain unknown. |
| Master | `[117,123)` | Number of body blocks per branch. The decoder handles 1–20 and recognizes zero. |
| Reply | `[29,34)`, bit 45 | A category and a conditional timing hint. The table below gives the observed rule. |
| Reply | `[156,160)`, `[160,164)` | Four flags each for current-slot primary exponents ≥12 and ≥10, respectively. |

| Master profile | Reply category | Predicted window |
| --- | --- | --- |
| `0/01` | 11 or 18 | Late |
| `1/10` | 11 | Early when reply bit 45 is zero, late when it is one |
| `1/10` | 18 / 19 | Early / late, respectively |

Unknown combinations still count as received headers. They receive no timing prediction. The score compares the prediction with the window determined from sample positions. Every scored match or mismatch leaves the audio path alone.

## A third profile on the 5.2 GHz pair

A QuadRF listening to a playing HW-Q990F on 5154.35 / 5158.35 MHz saw `0/11` in **all 5,802 checked masters** over 26.28 seconds of processed RF. Mean master spacing was 4,519.83 µs. Of 5,762 checked short replies, 5,735 could be linked to a bounded timing window. All 5,735 fell in the late window, with a mean delay of 4,061.33 µs. The other 27 have no assigned timing.

| Profile and reply category | Early | Late, live receiver | Late, separate 0.5 s clip |
| --- | ---: | ---: | ---: |
| `0/11`, category 11 | 0 in both sessions | 3,190 | 62 |
| `0/11`, category 19 | 0 in both sessions | 2,545 | 47 |

The separate clip used the Python receive path and reproduced the pattern. The profile expands the observed field combinations on this band. Its timing association remains an observation from one soundbar. The fixed prediction table above stays independent of this new sample, so the UI can show **No comparisons** alongside measured early/late counts.

In the live sample, **45,880 of 45,880** comparable current-slot precision bits matched checked audio rows, including 30,082 set bits. In **1,612** comparisons the preceding and current master predicted opposite bits. Every one followed the current master. The separate clip gave 872/872 matches with zero eligible threshold changes.

## Checking the audio flags

The four bits in each flag field correspond, most significant first, to primary row groups 0, 8, 16 and 24. For each linked reply the receiver compares each bit with the exponent taken from checked primary rows in its master. Missing rows and groups with conflicting exponents contribute no comparison. Set-bit counts help distinguish a mostly-zero workload from one that exercises the thresholds.

**Matches when the audio threshold changed** is a stricter check. It compares the same reply bit only when checked primary rows from two consecutive masters predict opposite values. Each match favors the current slot over the preceding one. An empty denominator means the receiver has yet to see an eligible change. Several bits or two replies can describe the same audio slot, so comparisons should not be treated as independent trials.

The fields have demonstrated correlations with timing and audio precision. Their manufacturer-assigned names, physical speaker roles and any acknowledgement meaning remain open. In particular, a group that stays below a threshold throughout a session gives no evidence about its behavior above the threshold.

## Inspecting the numbers

Read `GET /api/status` and look under `job.protocol`. Both the native live receiver and the Python clip decoder feed the same analyzer. The API reports aggregate observations without audio samples or raw header words. The tests build synthetic frames, including deliberately wrong predictions, absent rows and broken timing intervals. [Analyzer](../samsung_wireless_audio/quadrf_protocol.py) · [Exchange tests](../tests/test_quadrf_protocol.py)

## Signal strength and soundbar identity

**RSSI** is the received in-channel burst power in dBFS. Zero dBFS corresponds to a full-scale complex sinusoid at the decoder input. The **background** reading measures the same channel immediately before the burst. During live tracking, both use the exact combined signal fed to the decoder. Selecting one antenna measures that antenna. A clip uses the board's selected receive path. Receiver gain, AGC and beam weights affect these levels. Converting them to antenna-port dBm would require a measured RF calibration for each gain and receive path. [QuadRF hardware and gain controls](https://scalerf.com/docs/)

Each measurement uses two Hann-windowed 512-sample intervals on the nominal 20 MS/s clock. The burst window starts 6.4 µs after a checked master begins. The background window starts 70 µs before it. The meter removes DC and integrates the same 4 MHz around the master channel in each spectrum. It samples up to eight eligible masters per processing window. RSSI and background average linear powers. Estimated SNR is `10 log10((burst − background) / background)` over the unclipped pairs. Interference present before the burst counts toward the background. A dash means the available samples cannot support the estimate. Live readings cover the most recently processed receive window, while a clip summarizes the capture.

**RF identity investigation.** As a separate experiment we compared a known network identifier with checked speaker-link traffic. The local HW-Q990F advertised a 48-bit AirPlay `deviceid`. We searched for those 48 contiguous bits at every offset inside each checked information word, in either byte order and either bit order per byte.

On one HW-Q990F, three separate reads across the 5.2 and 5.8 GHz pairs yielded 225 checked masters and 220 checked replies. None contained the unit's advertised AirPlay ID under those four representations. Of the 124 master information bits, the same 117 positions held constant over two low-band reads. Fixed framing, reserved bits and a unit-specific field could all produce that result. A labeled speaker-radio ID from the same unit, a pairing capture with a known change, or captures from independently identified units would help distinguish them. Ordinary playback may omit the pairing address entirely.

A second series examined the radio headers directly. Across both bands, bits `[0,26)` and `[40,114)` stayed constant in all 287 checked masters. The first 26 bits also had exactly the same value in all 285 checked replies. That prefix alone cannot distinguish the sending soundbar from a replying speaker in this exchange. A common framing prefix and a shared pairing identifier are both compatible with these observations. Only one soundbar was available.

## Speaker reply tracks

Two protected reply bits, `[110,112)`, distinguish three observed reply groups on this installation. In two 5.8 GHz runs, **102 and 98** master exchanges contained both checked replies. Within every one of those pairs, bits 110 and 111 differed. Only positions 29, 30, 44, 45, 110 and 111 differed in any pair. Positions 110 and 111 were the only ones that differed in every pair in both runs.

| Separately acquired validation data | RF tag | Checked replies |
| --- | --- | ---: |
| 5.2 GHz, late window | `11` | 333 across both RF channels |
| 5.8 GHz, early window | `01` | 84 on the lower RF channel |
| 5.8 GHz, late window | `10` | 144 on the lower RF channel |

Within either high-band window, the two common reply categories had very similar relative phases across the four antennas. Between windows, both phases and per-element levels differed markedly. This supports tracking the two reply groups separately. A two-bit tag has only four possible values. The physical speaker names, persistence through re-pairing, and uniqueness across installations are unverified.

The tracker assigns a reply to a window using its measured delay from the latest checked **same-channel** master in the same driver read, within 5 µs of either window center. This allows tracking when the other channel's closing master is weak. The stricter exchange statistics above still require the closing master. Tag bits are read independently after the timing assignment. A track can show multiple tag values. Neither tag nor bearing gates audio decoding.

The array measures four-channel phase and power during the header of each source. The table exposes repeat observations, relative bearing estimates and the strongest receive element. An unresolved bearing means the measured phases did not support a direction on the array model. The strongest element is a receive antenna, not a left/right speaker label. Live observations expire after five missed receive windows. In two-band mode the receiver measures eight 100-ms reads per visit, rotates through the antennas for decoding, and replaces each band's results on the next pass. A missing reply in one pass can also reflect reception loss.
