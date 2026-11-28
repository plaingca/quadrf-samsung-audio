# Samsung Audio for QuadRF

Most people find their soundbar by looking under the TV. We used a four-element phased array.

QuadRF listens to the Samsung HW-Q990F wireless speaker link, decodes the audio on the board, and streams it to a browser on your local network. **Track transmitter** also shows which direction the signal comes from and how much gain the four antennas get by working together. [Jump to installation](#install-on-the-quadrf)

<img src="docs/screenshots/receive-beam.png" width="780" alt="QuadRF receive beam showing a signal 22° left and 8° up, with 93% coherence and 5.5 dB estimated combining gain.">

The green dot is the estimated direction relative to the front of the array. In this room, “over there” turned out to be 22° left and 8° up.

## Install on the QuadRF

Use a **QuadRF Pi 5 running the stock 64-bit DietPi image** with the QuadRF GUI and SoapySDR driver installed. Run these commands in a terminal **on the board**. APT installs the app and its dependencies, including FFmpeg.

```sh
release=https://github.com/plaingca/quadrf-samsung-audio/releases/latest/download
curl -fL "$release/quadrf-samsung-audio_arm64.deb" -o quadrf-samsung-audio_arm64.deb &&
curl -fL "$release/SHA256SUMS" -o quadrf-samsung-audio.SHA256SUMS &&
sha256sum -c quadrf-samsung-audio.SHA256SUMS &&
sudo apt install ./quadrf-samsung-audio_arm64.deb
```

You can also download the package on another computer and copy it to the board. [Latest release and checksums](https://github.com/plaingca/quadrf-samsung-audio/releases/latest)

## Listen

1. Start playing audio on the HW-Q990F. Open the **QuadRF app launcher** and choose **Samsung Audio**. The desktop shortcut opens the same app.
2. On your phone, open **http://quadrf.local:8097/** while connected to the board’s network. If your board uses a different hostname, use its hostname or IP address.
3. Start with **5.2 GHz pair**, **50 dB** and **Track transmitter**, then tap **Listen live**. Use **Stop listening** to release the receiver for another app.

<img src="docs/screenshots/mobile-player.png" width="340" alt="Mobile browser playing the live four-antenna stream, with a waveform, playback controls, and stereo output selected.">

The QuadRF delivers 20 million samples per antenna every second. The phone gets a play button and takes all the credit.

**Test sound** plays a left/right test tone through the browser, even without a speaker signal. If the tone plays but live audio is silent, check the **Reception** panel for accepted rows. Try the **5.8 GHz pair** while the soundbar is playing. **Capture clip** records a short excerpt for replay. The native player offers stereo, either stream pair, or mono.

In **Soundbar signal**, watch **SNR** while moving or aiming the QuadRF. A higher reading means the soundbar stands farther above the local background. **RSSI** shows how strong the bursts are at the decoder in dBFS. Keep receiver gain fixed when comparing positions.

<img src="docs/screenshots/signal.png" width="355" alt="Live soundbar burst measurements with estimated SNR, relative signal strength and in-channel background.">

The wireless speaker-link ID is still an open question. [Signal measurements and identity investigation](docs/protocol.md#signal-strength-and-soundbar-identity)

### Track the speakers

In **Soundbar and speaker replies**, tap **Track both bands**. The QuadRF revisits the two RF pairs and shows the soundbar master and each repeatable speaker reply, with its observed RF tag, bearing when resolved, and strongest antenna. On our system the three reply tracks carried tags `11`, `01` and `10`. Their left, right and subwoofer assignments are unverified. Each band heading shows its latest completed pass.

Use **Stop tracking** before starting audio. During **Listen live** with **Track transmitter**, the same panel follows replies on the selected audio band. [How the receiver distinguishes replies](docs/protocol.md#speaker-reply-tracks)

<img src="docs/screenshots/speaker-tracks.png" width="620" alt="Two-band scan showing the soundbar master on each band and three separate speaker reply tracks with RF tags 11, 01 and 10.">

The decoder has been tested with the HW-Q990F. Speaker assignments and the source audio clock are still under investigation. Bearing is relative to the face of the QuadRF. [Receiver and beamforming guide](docs/quadrf.md)

## Inside the speaker link

Expand **On-air protocol** during playback or after a clip. It shows the spacing between masters, when the speakers reply, and how often the protected header bits predict the reply timing and audio exponents. Apparently even the subwoofer has a meeting every 4.52 milliseconds. [Protocol field map and measurement method](docs/protocol.md)

<img src="docs/screenshots/protocol.png" width="780" alt="Live protocol inspector showing profile 0/11, two reply categories in the late window, and the results of checking audio flags against decoded rows.">

## Update or remove

Stop listening, repeat the install commands, then stop and relaunch **Samsung Audio** in the QuadRF launcher. To uninstall, run `sudo apt remove quadrf-samsung-audio`. For startup errors, check `journalctl -u quadrf-samsung-audio -n 50 --no-pager`.

## Build and test

On a Debian ARM64 board with the QuadRF Pi 5 CPU, build the same package from source. On an x86-64 Debian build machine, install `g++-aarch64-linux-gnu` and set `CXX=aarch64-linux-gnu-g++` for the package build.

```sh
sudo apt install g++ python3 python3-numpy python3-scipy ffmpeg
OPENBLAS_NUM_THREADS=1 python3 -m unittest discover -s tests
bash examples/smoke.sh
python3 integration/quadrf/build_deb.py dist
```

The tests and smoke example use generated inputs and run offline. The receiver opens the radio when you start a capture or a live session.

Licensed under [GPL-2.0-only](LICENSE). [Source provenance and trademarks](NOTICE.md)
