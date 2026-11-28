"""Build the installable QuadRF package with an AArch64 C++ compiler."""
import argparse
import gzip
import io
from pathlib import Path, PurePosixPath
import re
import tarfile
import os
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NAME = 'quadrf-samsung-audio'


def source(path):
    data = path.read_bytes()
    return data if path.suffix == '.png' else data.replace(b'\r\n', b'\n')


def tarball(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.GNU_FORMAT) as archive:
        parents = {parent for name, _, _ in entries for parent in PurePosixPath(name).parents}
        for parent in sorted(parents):
            info = tarfile.TarInfo('./' if str(parent) == '.' else './' + str(parent))
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            info.uname = info.gname = 'root'
            archive.addfile(info)
        for name, data, mode in entries:
            info = tarfile.TarInfo('./' + name)
            info.size, info.mode = len(data), mode
            info.uname = info.gname = 'root'
            archive.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), mtime=0)


def build(destination):
    version = re.search(r'^__version__ = "([\d.]+)"', (ROOT/'samsung_wireless_audio/__init__.py').read_text(), re.M)[1] + '-1'
    control = f"""Package: {NAME}
Version: {version}
Section: hamradio
Priority: optional
Architecture: arm64
Maintainer: plaingca <6383658+plaingca@users.noreply.github.com>
Depends: python3 (>= 3.10), python3-numpy (>= 1.24), python3-scipy (>= 1.10), libc6, libstdc++6, libgcc-s1, quadrf-soapy, quadrf-gui, ffmpeg, curl, xdg-utils
Description: QuadRF Samsung HW-Q990F speaker-link receiver and mobile audio player
"""
    metadata = [('control', control.encode(), 0o644), ('postinst', source(HERE/'postinst'), 0o755),
                ('prerm', source(HERE/'prerm'), 0o755), ('postrm', source(HERE/'postinst'), 0o755)]
    lib = 'usr/lib/' + NAME
    files = [(f'{lib}/open-app', source(HERE/'open-app'), 0o755)]
    for directory, name in (('lib/systemd/system', NAME+'.service'), ('usr/share/applications', NAME+'.desktop'),
                            ('usr/share/quadrf/apps.d', NAME+'.json')):
        files.append((directory+'/'+name, source(HERE/name), 0o644))
    with tempfile.TemporaryDirectory() as tmp:
        native = Path(tmp) / 'live_demod.so'
        subprocess.run([os.environ.get('CXX', 'c++'), '-std=c++17', '-O3', '-mcpu=cortex-a76',
                        '-shared', '-fPIC', str(HERE/'live_demod.cpp'), str(ROOT/'tools/fast_chase.cpp'),
                        '-o', str(native)], check=True)
        data = native.read_bytes()
        if data[:6] != b'\x7fELF\x02\x01' or int.from_bytes(data[18:20], 'little') != 183:
            raise ValueError('An AArch64 compiler is required for the QuadRF package')
        files.append((lib+'/samsung_wireless_audio/live_demod.so', data, 0o644))
    package = ROOT / 'samsung_wireless_audio'
    for path in sorted([*package.glob('*.py'), *package.glob('*.html'), *(package/'quadrf_web').glob('*')]):
        files.append((lib+'/'+path.relative_to(ROOT).as_posix(), source(path), 0o644))
    files.append(('usr/share/pixmaps/'+NAME+'.png', source(package/'quadrf_web/icon.png'), 0o644))
    for name in ('LICENSE', 'NOTICE.md'):
        files.append(('usr/share/doc/'+NAME+'/'+name, source(ROOT/name), 0o644))
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f'{NAME}_{version}_arm64.deb'
    with output.open('wb') as archive:
        archive.write(b'!<arch>\n')
        for name, data in [('debian-binary', b'2.0\n'), ('control.tar.gz', tarball(metadata)),
                           ('data.tar.gz', tarball(files))]:
            # The Debian binary format is an ar archive with these three members.
            header = f'{name + "/":<16}{0:<12}{0:<6}{0:<6}{"100644":<8}{len(data):<10}'
            archive.write(header.encode('ascii') + bytes((96, 10)) + data)
            if len(data) % 2:
                archive.write(b'\n')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    print(build(parser.parse_args().destination))
