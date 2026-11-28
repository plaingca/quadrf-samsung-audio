# SPDX-License-Identifier: GPL-2.0-only
"""QuadRF launcher service. Opening the interface leaves the receiver idle."""
import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import multiprocessing
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit
import uuid

from .quadrf_receiver import capture_clip, sound_check
from .quadrf_stream import AUDIO_RATE, monitor, track_speakers

ASSETS = Path(__file__).parent / 'quadrf_web'
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'), '/app.js': ('app.js', 'text/javascript'),
          '/style.css': ('style.css', 'text/css'), '/icon.png': ('icon.png', 'image/png'),
          '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json')}


class ReceiverApp:
    def __init__(self, capture=capture_clip, live=monitor):
        self.capture = capture
        self.live = live
        self.lock = threading.Lock()
        self.job = dict(phase='idle', message='Ready to capture', headers=0, blocks=0, progress=0)
        self.last = None
        self.audio = {}
        self.worker = None
        self.closing = False
        self.token = None
        self.lease = 0
        self.ready = threading.Condition(self.lock)
        self.pcm = deque(maxlen=36)
        self.sequence = 0
        self.encoders = threading.BoundedSemaphore(3)

    def snapshot(self):
        with self.lock:
            return dict(job=self.job.copy(), last=self.last)

    def start(self, options, live=False, tracking=False):
        if not isinstance(options, dict):
            raise ValueError('Expected capture settings')
        band, antenna, seconds = (options.get(key) for key in ('band', 'antenna', 'seconds'))
        single = type(antenna) is int and antenna in range(1, 5)
        gain = options.get('gain')
        if gain is not None and (type(gain) is not int or gain not in (20, 30, 40, 50)):
            raise ValueError('Choose a listed RF gain.')
        if (band not in ('low', 'high') or not (single or antenna == 'track')
                or type(seconds) not in (float, int) or seconds not in (.5, 1, 2)):
            raise ValueError('Choose a listed band, antenna and capture length.')
        key = options.get('stream_key')
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key)):
            raise ValueError('Invalid stream key')
        with self.lock:
            if self.closing or (self.worker and self.worker.is_alive()):
                raise RuntimeError('The receiver is busy.')
            self.job = dict(phase='receiving', message='Scanning both speaker bands' if tracking else 'Receiving RF samples',
                            band=band, headers=0, blocks=0, progress=0, live=live, tracking=tracking)
            self.token = (key or uuid.uuid4().hex) if live or tracking else None
            self.pcm.clear()
            self.sequence = 0
            self.ready.notify_all()
            self.lease = time.monotonic() + 12
            self.worker = threading.Thread(target=self._run, args=(band, antenna, seconds, live, gain, tracking))
            self.worker.start()
            return self.token

    def heartbeat(self, token, stop=False):
        with self.lock:
            if not self.token or self.token != token:
                raise ValueError('Listening session has ended.')
            self.lease = 0 if stop else time.monotonic() + 12
            if stop:
                self.token = None
                self.ready.notify_all()

    def stopping(self):
        with self.lock:
            return self.closing or time.monotonic() >= self.lease

    def _progress(self, fraction, headers, blocks):
        with self.lock:
            self.job.update(phase='decoding', message='Checking speaker frames', progress=fraction,
                            headers=headers, blocks=blocks)

    def _beam(self, state):
        with self.lock:
            self.job['beam'] = state
            if state['state'] in ('Searching', 'Reacquiring'):
                self.job.update(message='Searching for the speaker link', phase='receiving')

    def _sources(self, band, visit, sources, headers, seconds):
        with self.lock:
            bands = dict(self.job.get('source_bands', {}))
            bands[band] = dict(visit=visit, sources=sources)
            self.job.update(source_bands=bands, headers=self.job['headers']+headers,
                            seconds=round(self.job.get('seconds', 0)+seconds, 3),
                            message='Tracking soundbar and speaker replies')

    def _run(self, band, antenna, seconds, live, gain, tracking):
        def publish(result, clips):
            with self.lock:
                self.job.update(result, phase='receiving' if live else 'done', progress=1)
                if live:
                    self.pcm.append(clips)
                    self.sequence += 1
                    self.ready.notify_all()
                elif clips:
                    clip_id = uuid.uuid4().hex
                    self.last = dict(id=clip_id, band=band, antenna=antenna, mixes=list(clips),
                                     duration=result['duration'], peaks=result['peaks'], coverage=result['coverage'])
                    # Keep the prior clip available to in-flight requests.
                    if len(self.audio) >= 2:
                        del self.audio[next(iter(self.audio))]
                    self.audio[clip_id] = clips
        try:
            kwargs = {'beam_status': self._beam} if antenna == 'track' else {}
            if gain is not None:
                kwargs['gain'] = gain
            if tracking:
                track_speakers(gain, self._sources, self.stopping)
                with self.lock:
                    self.job.update(phase='done', message='Speaker tracking stopped', tracking=False)
            elif live:
                self.live(band, antenna, seconds, self._progress, publish, self.stopping, **kwargs)
                with self.lock:
                    self.job.update(phase='done', message='Live listening stopped', live=False)
            else:
                publish(*self.capture(band, antenna, seconds, self._progress, **kwargs))
        except Exception as exc:
            with self.lock:
                self.job.update(phase='error', live=False, tracking=False, message=str(exc) or 'Capture failed')
        finally:
            with self.lock:
                self.token = None
                self.ready.notify_all()

    def stream_start(self, token):
        with self.ready:
            self.ready.wait_for(lambda: self.token == token or self.closing, timeout=1.5)
            if self.closing or self.token != token or not self.job.get('live'):
                return None
            return max(0, self.sequence - 3)

    def stream_block(self, token, seq):
        with self.ready:
            self.ready.wait_for(lambda: self.token != token or self.closing or self.sequence > seq, timeout=2)
            if self.token != token or self.closing:
                return seq, None
            first = self.sequence - len(self.pcm)
            if seq < first:  # A stalled HTTP client fell outside the bounded buffer.
                return seq, None
            if seq == self.sequence:
                return seq, b''
            return seq+1, self.pcm[seq-first]

    def lookup(self, clip_id, mix):
        with self.lock:
            return self.audio.get(clip_id, {}).get(mix)

    def close(self):
        with self.lock:
            self.closing = True
            self.ready.notify_all()
            worker = self.worker
        if worker:
            worker.join()


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body=b'', kind='text/plain', headers=None):
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != 'HEAD':
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def audio(self, data):
        # Mobile Safari probes media with byte ranges, including bytes=0-1.
        headers = {'Accept-Ranges': 'bytes'}
        value = self.headers.get('Range')
        if not value:
            return self.reply(200, data, 'audio/wav', headers)
        match = re.fullmatch(r'bytes=(\d{0,12})-(\d{0,12})', value)
        if match and any(match.groups()):
            low, high = match.groups()
            start = int(low) if low else max(0, len(data) - int(high))
            end = min(len(data) - 1, int(high)) if low and high else len(data) - 1
            if 0 <= start <= end:
                headers['Content-Range'] = f'bytes {start}-{end}/{len(data)}'
                return self.reply(206, data[start:end+1], 'audio/wav', headers)
        self.reply(416, headers={'Content-Range': f'bytes */{len(data)}'})

    def live_audio(self, token, mix):
        app = self.server.app
        seq = app.stream_start(token)
        if seq is None:
            return self.reply(404)
        if self.command == 'HEAD':
            return self.reply(200, kind='audio/mpeg')
        if not app.encoders.acquire(blocking=False):
            return self.reply(503)
        filters = {'first': 'stereo|c0=c0|c1=c1', 'second': 'stereo|c0=c2|c1=c3',
                   'mix': 'stereo|c0=0.5*c0+0.5*c2|c1=0.5*c1+0.5*c3',
                   'mono': 'mono|c0=0.25*c0+0.25*c1+0.25*c2+0.25*c3'}
        encoder = None
        feeder = None
        done = threading.Event()
        try:
            encoder = subprocess.Popen([
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-probesize', '32', '-analyzeduration', '0',
                '-f', 's16le', '-ar', str(AUDIO_RATE), '-ac', '4', '-i', 'pipe:0',
                '-af', 'pan='+filters[mix], '-ar', '48000', '-c:a', 'libmp3lame', '-b:a', '128k',
                '-write_xing', '0', '-flush_packets', '1', '-f', 'mp3', 'pipe:1'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            def feed():
                cursor = seq
                try:
                    with encoder.stdin as sink:
                        while not done.is_set():
                            cursor, data = app.stream_block(token, cursor)
                            if data is None:
                                return
                            if data:
                                sink.write(data)
                                sink.flush()
                except (OSError, ValueError):
                    pass
            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()
            self.send_response(200)
            self.send_header('Content-Type', 'audio/mpeg')
            self.send_header('Cache-Control', 'no-store, no-transform')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.connection.settimeout(5)
            while data := encoder.stdout.read1(4096):
                self.wfile.write(data)
                app.heartbeat(token)
        except (OSError, ValueError):
            pass
        finally:
            done.set()
            if encoder is not None:
                if encoder.poll() is None:
                    encoder.terminate()
                encoder.wait()
                encoder.stdout.close()
            if feeder:
                feeder.join(3)
            app.encoders.release()

    def valid_host(self):
        host = self.headers.get('Host', '')
        allowed = {socket.gethostname().lower(), socket.gethostname().lower() + '.local',
                   'localhost', self.connection.getsockname()[0]}
        return host.lower().split(':')[0] in allowed

    def do_GET(self):
        if not self.valid_host():
            return self.reply(403)
        path = urlsplit(self.path).path
        if path in STATIC:
            name, kind = STATIC[path]
            return self.reply(200, (ASSETS / name).read_bytes(), kind)
        if path == '/api/status':
            return self.reply(200, json.dumps(self.server.app.snapshot()).encode(), 'application/json')
        stream = re.fullmatch(r'/live/([0-9a-f]{32})/(mix|first|second|mono)\.mp3', path)
        if stream:
            return self.live_audio(*stream.groups())
        if path == '/sound-check.wav':
            return self.audio(self.server.tone)
        match = re.fullmatch(r'/audio/([0-9a-f]{32})/(mix|first|second|mono)\.wav', path)
        if match:
            data = self.server.app.lookup(*match.groups())
            if data is not None:
                return self.audio(data)
        self.reply(404)

    do_HEAD = do_GET

    def do_POST(self):
        host = self.headers.get('Host', '')
        if not self.valid_host() or self.headers.get('Origin') not in (None, 'http://' + host, 'https://' + host):
            return self.reply(403)
        if self.path not in ('/api/capture', '/api/listen', '/api/track', '/api/keepalive', '/api/stop'):
            return self.reply(404)
        if self.headers.get_content_type() != 'application/json':
            return self.reply(415)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 1 <= size <= 1024:
                return self.reply(400)
            data = json.loads(self.rfile.read(size))
            if self.path in ('/api/keepalive', '/api/stop'):
                self.server.app.heartbeat(data, stop=self.path == '/api/stop')
            else:
                token = self.server.app.start(data, live=self.path == '/api/listen', tracking=self.path == '/api/track')
                if token:
                    return self.reply(202, json.dumps(token).encode(), 'application/json')
        except ValueError as exc:
            return self.reply(400, str(exc).encode())
        except RuntimeError as exc:
            return self.reply(409, str(exc).encode())
        self.reply(202)

    def log_message(self, fmt, *args):
        if self.path != '/api/status' and not self.path.startswith('/live/'):
            super().log_message(fmt, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8097)
    args = parser.parse_args()
    with (ProcessPoolExecutor(3, mp_context=multiprocessing.get_context('spawn')) as pool,
          ThreadingHTTPServer((args.bind, args.port), Handler) as server):
        server.app = ReceiverApp(partial(capture_clip, pool=pool), monitor)
        server.tone = sound_check()
        def stop(signum, frame):
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, stop)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.app.close()


if __name__ == '__main__':
    main()
