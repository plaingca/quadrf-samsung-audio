# Inside the HW-Q990F speaker link

Open **Samsung Audio**, tap **Listen live** or **Capture clip**, and scroll to **On-air protocol**. The panel counts checked master and short reply headers. A body-free master still provides a timing reference. Expand **What do the header bits predict?** to compare the bits with independent observations of RF timing and decoded audio rows.

## Reading an exchange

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
