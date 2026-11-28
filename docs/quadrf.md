# Samsung Audio for QuadRF

Open **Samsung Audio** in the QuadRF app launcher. Once launched, the phone
player is also available at `http://quadrf.local:8097/` on the board's network.
The desktop icon starts the same service through the QuadRF control panel.

## Listen

1. Play audio on the HW-Q990F. Start with the **5.2 GHz pair**, **50 dB** gain
   and **Track transmitter**. The second preset covers 5837.35 / 5841.35 MHz.
2. Tap **Listen live** to start the receiver and enable browser sound. **Stop
   listening** releases the radio. Leaving the page stops the live session.
   An active audio connection keeps the receiver running. Once the board detects a disconnect, its lease expires within 12 seconds.
3. **Capture clip** takes a single 0.5, 1 or 2 second RF window. Tap the native
   player to audition the result. **Loop clip** repeats it. **Test sound** plays
   a quiet left tone followed by a right tone through the phone's current audio
   output. Set volume with the phone's hardware controls.

The four streams have provisional roles. Choose the full stereo mix, a pair,
or mono. Live playback uses a single 128 kb/s MP3 stream at 48 kHz. You can
change the output while listening. Clips use 48 kHz PCM WAV. The live
renderer places checked audio on the inferred RF clock (about 42,478 audio
frames per second). Continuous reads share complete RF bursts and the two later slots that can
carry refinements. The receiver checks alternating master timing across each
join. Short bracketed holes can be interpolated. Longer holes
play as silence. The gain stays fixed across live windows.

**Reception** shows cumulative checked headers, accepted rows, RF time and
dropped windows. Decode time and recovered sample percentages describe the
latest window. The four percentages count actually recovered primary
samples before concealment. RF read faults count driver interruptions and
short reads independently of the software queue. Raw RF stays in memory.

## Transmitter lock and bearing

Live tracking samples all four array elements simultaneously. Checked master
bursts on the selected pair supply the per-element phase and amplitude
estimates. The receiver updates the coherent sum from those same samples
during playback. Two qualifying windows establish tracking. Loss of checked
masters holds the previous weights briefly, then restarts acquisition.

**Receive beam** plots the estimated azimuth and elevation relative to the
array face. Zero points forward. Positive azimuth points right and positive
elevation points up. A dashed second marker indicates another direction that
fits the measurements nearly as well. This front-hemisphere estimate uses
QuadRF's published example geometry and nominal boresight phase offsets.
Reflections, front/back ambiguity and unit-specific calibration limit absolute
accuracy. Two compatible transmitters sharing a pair can be indistinguishable.

The panel shows each element's wideband RMS level in dBFS and applied
combining phase. Coherence describes how consistently phase agrees between
elements on the checked bursts. Estimated combining gain compares coherent
output power to the sum of element powers with the same weights and uncorrelated
phases. Four equal coherent inputs approach 6 dB. It is a model-based estimate.

For a finite clip, the FPGA selects a receive beam using short probes of
checked master frames before capturing. Its displayed phase settings describe
that capture. Direction measurements are available during live four-element
tracking.

Selecting **Antenna 1–4** bypasses tracking for a single-element comparison.
The receiver restores the prior frequency, gain mode, gain, sample rate and
array settings after use. The default service uses the stock DietPi account
and the launcher's exclusive-radio handling.

## Install or rebuild

Build on the QuadRF Pi 5 with Python 3.10 or newer and a C++17 compiler.
For a cross-build set `CXX=aarch64-linux-gnu-g++`. The package contains the
native Cortex-A76 decoder. The board needs the QuadRF GUI, SoapySDR and FFmpeg.

```sh
python3 integration/quadrf/build_deb.py dist
```

Then install it on the board.

```sh
sudo apt install ./dist/quadrf-samsung-audio_*_arm64.deb
```

Installation registers the launcher entry. Launching serves the UI. RF starts
when the user chooses a capture or live session. On a system with a customized
operator account, override `User=` in the service using `systemctl edit`.
To remove the package, use `sudo apt remove quadrf-samsung-audio`.

To preview the interface on a development machine with the Python package
installed, run `samsung-audio-quadrf` and open `http://localhost:8097/`.
The sound test works offline. Real RF reception requires the QuadRF MIPI driver.
