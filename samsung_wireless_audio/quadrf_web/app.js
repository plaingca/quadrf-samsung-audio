"use strict";
const el = id => document.getElementById(id);
const audio = el("audio");
let clip = null;
let testing = false;
let busy = false;
let posting = false;
let connected = false;
let pollTimer;
let pollGeneration = 0;
let liveToken = null;
let trackingToken = null;
let heartbeatAt = 0;
let livePeaks = [];

function controls() {
  for (const id of ["capture", "band", "gain", "antenna", "seconds"]) {
    el(id).disabled = !connected || posting || busy || !!liveToken || !!trackingToken;
  }
  el("live").disabled = posting || !!trackingToken || (!liveToken && (!connected || busy));
  el("locate").disabled = posting || (!trackingToken && (!connected || busy || !!liveToken));
  el("locate").textContent = trackingToken ? "Stop tracking" : "Track both bands";
  el("live").textContent = liveToken ? "Stop listening" : "Listen live";
  el("test").disabled = !!liveToken;
  el("loop").disabled = !!liveToken;
  el("connection").classList.toggle("online", connected);
  el("connection").lastChild.textContent = connected ? "Connected" : "Offline";
}

function waveform() {
  const canvas = el("wave");
  const ctx = canvas.getContext("2d");
  const box = canvas.getBoundingClientRect();
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(box.width * scale));
  canvas.height = Math.max(1, Math.round(box.height * scale));
  ctx.scale(scale, scale);
  const mid = box.height / 2;
  ctx.fillStyle = "#516958";
  ctx.fillRect(0, mid, box.width, 1);
  const peaks = liveToken ? livePeaks : clip?.peaks;
  if (testing || !peaks?.length) return;
  ctx.fillStyle = "#b9ed98";
  const step = box.width / peaks.length;
  peaks.forEach((peak, index) => {
    const height = Math.max(1, peak * (box.height - 4));
    ctx.fillRect(index * step, mid - height / 2, Math.max(1, step * .57), height);
  });
}

function loadClip() {
  testing = false;
  el("test").textContent = "Test sound";
  el("play-error").hidden = true;
  el("mix").disabled = !clip;
  audio.loop = el("loop").checked;
  if (clip) {
    for (const option of el("mix").options) option.disabled = !clip.mixes.includes(option.value);
    if (!clip.mixes.includes(el("mix").value)) el("mix").value = clip.mixes[0];
    audio.src = "audio/" + clip.id + "/" + el("mix").value + ".wav";
    el("track").textContent = "Last capture · " + (clip.band === "low" ? "5.2" : "5.8") + " GHz · " + beamName(clip);
    el("length").textContent = clip.duration.toFixed(2) + " s";
  } else {
    audio.removeAttribute("src");
    audio.load();
    el("track").textContent = "Listen live or capture a clip to hear the speaker link.";
    el("length").textContent = "";
  }
  waveform();
}

function showError(text) {
  el("play-error").textContent = text;
  el("play-error").hidden = false;
}

function options() {
  const beam = el("antenna").value;
  return {band: el("band").value, gain: el("gain").value ? Number(el("gain").value) : null,
    antenna: beam === "track" ? beam : Number(beam), seconds: Number(el("seconds").value)};
}

function beamName(item) {
  return item.antenna === "track" ? "Four-element beam" : "Antenna " + item.antenna;
}

function post(path, value, keepalive = false) {
  return fetch("api/" + path, {method: "POST", keepalive,
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(value)});
}

function playStream(token) {
  audio.loop = false;
  audio.src = "live/" + token + "/" + el("mix").value + ".mp3";
  audio.play().catch(error => {
    if (token === liveToken && error.name !== "AbortError") showError("Tap Play to hear the live stream.");
  });
}

function stopLive() {
  const token = liveToken;
  if (!token) return;
  liveToken = null;
  post("stop", token, true).catch(() => {});
  audio.pause();
  livePeaks = [];
  loadClip();
  controls();
}

el("live").onclick = async () => {
  if (liveToken) { stopLive(); return; }
  posting = true;
  const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
  liveToken = key;
  ++pollGeneration;
  try {
    const settings = options();
    const request = post("listen", {...settings, stream_key: key});
    testing = false;
    el("test").textContent = "Test sound";
    el("play-error").hidden = true;
    el("mix").disabled = false;
    for (const option of el("mix").options) option.disabled = false;
    el("track").textContent = "Live listening · " + beamName(settings);
    el("length").textContent = "LIVE";
    if (navigator.audioSession) navigator.audioSession.type = "playback";
    playStream(key);
    controls();
    const response = await request;
    if (!response.ok) throw Error(await response.text() || "Could not start the receiver");
    busy = true;
  } catch (error) {
    stopLive();
    showError(error.message);
  } finally {
    posting = false;
    controls();
    poll();
  }
};
window.addEventListener("pagehide", stopLive);

function stopTracking() {
  if (!trackingToken) return;
  const key = trackingToken;
  trackingToken = null;
  post("stop", key, true).catch(() => {});
  controls();
}
window.addEventListener("pagehide", stopTracking);

el("locate").onclick = async () => {
  if (trackingToken) { stopTracking(); return; }
  ++pollGeneration;
  posting = true;
  trackingToken = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
  controls();
  try {
    const response = await post("track", {...options(), stream_key: trackingToken});
    if (!response.ok) throw Error(await response.text() || "Could not start speaker tracking");
    heartbeatAt = Date.now();
    busy = true;
  } catch (error) {
    stopTracking();
    showError(error.message);
  } finally {
    posting = false;
    controls();
    poll();
  }
};

el("test").onclick = async () => {
  if (testing) { loadClip(); return; }
  testing = true;
  el("play-error").hidden = true;
  el("test").textContent = "Close sound test";
  el("mix").disabled = true;
  el("track").textContent = "Sound test · Left tone, then right tone";
  el("length").textContent = "2.00 s";
  audio.src = "sound-check.wav";
  audio.loop = false;
  waveform();
  try { await audio.play(); }
  catch { if (testing) showError("Tap Play to hear the sound test."); }
};
audio.addEventListener("error", () => {
  if (audio.hasAttribute("src")) showError("Audio unavailable. Check the receiver connection and try again.");
});
el("mix").onchange = async () => {
  if (liveToken) { playStream(liveToken); return; }
  const playing = !audio.paused && !audio.ended;
  loadClip();
  if (playing) {
    try { await audio.play(); } catch { showError("Tap Play to hear this output."); }
  }
};
el("loop").onchange = () => { audio.loop = !testing && el("loop").checked; };
el("band").onchange = () => {
  el("frequencies").textContent = el("band").value === "low" ? "5154.35 / 5158.35 MHz" : "5837.35 / 5841.35 MHz";
};

function renderSignal(job) {
  const s = job.signal;
  const reading = (v, unit) => v == null ? "—" : v.toFixed(1) + " " + unit;
  el("signal-state").textContent = job.live ? "Live" : s ? "Last reading" : "";
  el("signal-snr").textContent = reading(s?.snr_db, "dB");
  el("signal-rssi").textContent = reading(s?.rssi_dbfs, "dBFS");
  let note = "Start listening or capture a clip to measure the soundbar.";
  if (s?.bursts) {
    note = "Background " + reading(s.floor_dbfs, "dBFS") + " · " + s.bursts + " measured bursts. ";
    if (s.clipped) note += s.clipped + " reached the digital limit. Try less RF gain.";
    else if (s.snr_db == null) note += "Too little separation or background energy to estimate SNR.";
    else note += "Aim for a higher SNR. Compare signal strength at the same RF gain.";
  } else if (s || job.live) note = "Waiting for a checked soundbar burst and a background sample.";
  el("signal-note").textContent = note;
}

function renderProtocol(job) {
  const p = job.protocol;
  const hasFrames = p && p.masters + p.replies > 0;
  el("protocol-data").hidden = !hasFrames;
  el("protocol-state").textContent = job.live ? "Live" : p ? "Last session" : "";
  if (!hasFrames) {
    el("protocol-summary").textContent = p || job.live
      ? "No checked headers in this session yet."
      : "Listen live or capture a clip to inspect the speaker exchange.";
    return;
  }
  const n = value => value.toLocaleString();
  const ratio = (matches, tested) => tested ? n(matches) + " / " + n(tested) : "No comparisons";
  el("protocol-summary").textContent = n(p.masters) + " masters (" + n(p.empty) + " body-free) · " + n(p.replies) + " short replies";
  el("master-period").textContent = p.mean_period_us == null ? "—" : (p.mean_period_us / 1000).toFixed(4) + " ms";
  el("period-evidence").textContent = "Mean spacing across " + n(p.intervals) + " adjacent, alternating-channel intervals.";
  const profiles = Object.entries(p.profiles).sort((a, b) => b[1] - a[1]);
  el("master-profiles").textContent = profiles.length ? "Master bits 26 / 44–45: " + profiles.map(([bits, count]) => bits + " × " + n(count)).join(" · ") : "";
  p.slots.forEach((slot, index) => {
    const cells = el("slot-" + index).cells;
    cells[1].textContent = n(slot.count);
    cells[2].textContent = slot.mean_us == null ? "—" : slot.mean_us.toFixed(1) + " µs";
  });
  el("unlinked").textContent = n(p.unlinked) + " replies without a confirmed timing window.";
  el("category-table").hidden = !p.categories.length;
  el("reply-categories").replaceChildren(...p.categories.map(item => {
    const row = document.createElement("tr");
    const profile = document.createElement("th");
    profile.scope = "row";
    profile.textContent = item.profile;
    row.appendChild(profile);
    for (const value of [item.category, item.early, item.late]) row.insertCell().textContent = n(value);
    return row;
  }));
  el("slot-hints").textContent = ratio(p.hint_matches, p.hints);
  el("precision-flags").textContent = ratio(p.flag_matches, p.flags);
  el("changed-flags").textContent = ratio(p.transition_matches, p.transitions);
  el("flag-note").textContent = n(p.set_flags) + " of the compared reply bits were set. The last check uses only cases where the current and previous audio exponents predict different bits.";
}

function sourceTable(name, band) {
  const box = document.createElement("div");
  const heading = document.createElement("h3");
  heading.textContent = (name === "low" ? "5.2 GHz" : "5.8 GHz") + (band.visit ? " · pass " + band.visit : "");
  box.append(heading);
  if (!band.sources.length) {
    const note = document.createElement("p");
    note.className = "sub";
    note.textContent = "No repeatable bursts in this reading.";
    box.append(note);
    return box;
  }
  const table = document.createElement("table");
  const head = table.createTHead().insertRow();
  for (const label of ["Track", "Bearing", "Strongest input"]) {
    const th = document.createElement("th"); th.scope = "col"; th.textContent = label; head.append(th);
  }
  const body = table.createTBody();
  for (const s of band.sources) {
    const tr = body.insertRow();
    const label = document.createElement("th");
    label.scope = "row";
    label.textContent = {master:"Soundbar", early:"Early reply", late:"Late reply"}[s.kind];
    const tags = Object.keys(s.tags || {}).sort();
    if (tags.length) {
      const tag = document.createElement("small");
      tag.textContent = "RF tag " + tags.join(" / ");
      label.append(tag);
    }
    const count = document.createElement("small");
    count.textContent = s.checked.toLocaleString() + " bursts" + (!band.visit && !s.fresh ? " · last seen" : "");
    label.append(count); tr.append(label);
    const dir = tr.insertCell();
    const angles = d => d.azimuth + "° / " + d.elevation + "°";
    dir.textContent = s.direction ? angles(s.direction) : "Unresolved";
    if (s.direction?.alternate) {
      const alt = document.createElement("small"); alt.textContent = "or " + angles(s.direction.alternate); dir.append(alt);
    }
    const power = tr.insertCell();
    const level = Math.max(...s.levels);
    power.textContent = "A" + (s.levels.indexOf(level) + 1) + " · " + level.toFixed(1) + " dBFS";
  }
  box.append(table);
  return box;
}

function renderSources(job) {
  const liveBand = job.beam?.sources && job.band ? {[job.band]: {sources: job.beam.sources}} : {};
  const bands = Object.entries(job.source_bands || liveBand);
  el("source-bands").replaceChildren(...bands.map(([name, band]) => sourceTable(name, band)));
  el("source-mode").textContent = job.tracking ? "Two-band scan" : job.live && bands.length ? "Live" : bands.length ? "Last reading" : "";
  el("sources-note").textContent = bands.length || job.tracking
    ? "Each reply track is a timing window on one band. RF tags can repeat. Bearings are azimuth / elevation. Physical speaker names are still unknown."
    : "Listen live with the four-element beam to follow one band, or track both bands to look for all replies.";
}

function renderTelemetry(job) {
  renderSources(job);
  renderSignal(job);
  renderProtocol(job);
  const beam = job.beam;
  for (const id of ["lock-row", "master-row"]) el(id).hidden = !beam;
  el("array-panel").hidden = !(beam && ("measured" in beam || beam.phases));
  el("stream-health").hidden = job.decode_ms === undefined;
  el("drop-row").hidden = job.dropped === undefined;
  el("dropped").textContent = job.dropped ?? 0;
  if (job.decode_ms !== undefined) {
    el("speed").textContent = job.decode_ms + " / " + job.window_ms + " ms";
    el("coverage").textContent = job.coverage.map(x => Math.round(100*x) + "%").join(" · ");
    el("faults").textContent = job.rx_faults;
  }
  if (!beam) return;
  el("lock-label").textContent = job.live ? "Transmitter lock" : "Last beam check";
  el("lock").textContent = beam.state;
  el("masters").textContent = beam.checked;
  const direction = beam.direction;
  const signed = n => (n > 0 ? "+" : "") + n + "°";
  el("bearing").textContent = direction ? signed(direction.azimuth) + " azimuth · " + signed(direction.elevation) + " elevation" : "Awaiting direction";
  el("point").hidden = !direction;
  const alt = direction?.alternate;
  el("alternate").hidden = !alt;
  el("angle-note").textContent = alt ? "Second possible direction: " + signed(alt.azimuth) + " azimuth, " + signed(alt.elevation) + " elevation." : "Relative to the array face. Positive angles point right and up.";
  for (const [id, value] of [["point", direction], ["alternate", alt]]) {
    if (value) {
      el(id).style.left = (50 + value.azimuth / 1.8) + "%";
      el(id).style.top = (50 - value.elevation / 1.8) + "%";
    }
  }
  el("coherence").textContent = beam.coherence == null ? "—" : Math.round(beam.coherence * 100) + "%";
  el("gain-db").textContent = beam.gain_db == null ? "—" : beam.gain_db.toFixed(1) + " dB";
  for (let ch = 0; ch < 4; ch++) {
    const cell = el("element-" + ch);
    cell.children[1].textContent = beam.levels ? beam.levels[ch].toFixed(1) + " dBFS" : "—";
    cell.children[2].textContent = beam.phases ? Math.round(beam.phases[ch]) + "°" : "—";
  }
}

async function poll() {
  const generation = ++pollGeneration;
  clearTimeout(pollTimer);
  try {
    const response = await fetch("api/status", {cache: "no-store"});
    if (!response.ok) throw Error();
    const {job, last} = await response.json();
    if (generation !== pollGeneration) return;
    connected = true;
    busy = ["receiving", "decoding"].includes(job.phase);
    if (trackingToken && !posting) {
      if (!job.tracking) stopTracking();
      else if (Date.now() - heartbeatAt >= 3000) {
        heartbeatAt = Date.now();
        post("keepalive", trackingToken).catch(() => {});
      }
    }
    el("message").textContent = job.message + (job.short_read ? " · Partial RF capture" : "");
    renderTelemetry(job);
    if (liveToken && !posting && !job.live && !busy) stopLive();
    if (liveToken && typeof job.peak === "number") {
      livePeaks.push(job.peak);
      if (livePeaks.length > 80) livePeaks.shift();
      waveform();
    }
    if (job.phase === "receiving") el("progress").removeAttribute("value");
    else el("progress").value = job.progress;
    el("headers").textContent = job.headers;
    el("blocks").textContent = job.blocks;
    el("captured").textContent = job.seconds === undefined ? "—" : job.seconds.toFixed(3) + " s";
    if ((last && last.id) !== (clip && clip.id)) {
      clip = last;
      if (!liveToken && !testing) loadClip();
    }
  } catch {
    if (generation !== pollGeneration) return;
    connected = false;
    el("signal-state").textContent = "Offline";
    el("message").textContent = "Receiver connection lost. Reconnecting…";
  } finally {
    controls();
    if (generation === pollGeneration) pollTimer = setTimeout(poll, busy ? 450 : 1250);
  }
}

el("form").onsubmit = async event => {
  event.preventDefault();
  if (busy || posting) return;
  posting = true;
  controls();
  try {
    const response = await post("capture", options());
    if (!response.ok) throw Error(await response.text() || "Capture request failed");
    busy = true;
    el("message").textContent = "Receiving RF samples";
  } catch (error) {
    showError(error.message);
  } finally {
    posting = false;
    controls();
  }
};
window.addEventListener("resize", waveform);
waveform();
poll();
