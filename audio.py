"""Audio assets, non-destructive arrangement, and the shared playback/export mixer."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
import json
import math
import os
import subprocess
import uuid
import wave
import zipfile

import numpy as np

RATE = 44_100
FADE = round(RATE * .008)


def uid():
    return uuid.uuid4().hex


def frames(seconds):
    return round(seconds * RATE)


def run(args, **kwargs):
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors='replace')[-1200:].strip() or 'Ошибка обработки аудио')
    return proc.stdout


def pcm(data):
    return np.rint(np.clip(data, -1, 1) * 32767).astype('<i2').tobytes()


def write_wav(path, data):
    with wave.open(str(path), 'wb') as out:
        out.setparams((2, 2, RATE, 0, 'NONE', ''))
        out.writeframes(pcm(data))


def decode(path):
    raw = run(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
               '-vn', '-ac', '2', '-ar', str(RATE), '-f', 'f32le', 'pipe:1'])
    if len(raw) < 8:
        raise ValueError(f'В файле нет аудио: {Path(path).name}')
    return np.frombuffer(raw, '<f4').reshape(-1, 2)


class Asset:
    def __init__(self, name, data):
        data = np.asarray(data, dtype=np.float32)
        if data.ndim != 2 or data.shape[1] != 2 or not len(data) or not np.isfinite(data).all():
            raise ValueError('Некорректные данные аудиодорожки')
        self.name = name
        self.data = data
        # A peak per 256 frames keeps zooming and scrolling independent of file size.
        self.peaks = np.maximum.reduceat(np.max(np.abs(data), axis=1), np.arange(0, len(data), 256))
        self.seconds = len(data) / RATE

    @classmethod
    def load(cls, path):
        return cls(Path(path).stem, decode(path))


@dataclass
class Clip:
    asset: str
    start: float
    trim_in: float
    trim_out: float
    duration: float
    gain: float = -3.
    pitch: float = 0.
    id: str = field(default_factory=uid)


class Project:
    def __init__(self):
        self.title = 'Новый ремикс'
        self.song = None
        self.stem = None
        self.stem_kind = ''
        self.bank = {}
        self.clips = []
        self.marks = {0: False}  # sample position -> use instrumental
        self.music_db = -3.
        self.bpm = 120.
        self.cache = {}

    @property
    def length(self):
        return max([len(self.song.data) if self.song else 0] +
                   [frames(c.start) + frames(c.duration) for c in self.clips])

    def add_clip(self, key, time):
        seconds = self.bank[key].seconds
        clip = Clip(key, time, 0., seconds, seconds)
        self.clips.append(clip)
        return clip

    def instrumental_at(self, frame):
        return self.marks[max(k for k in self.marks if k <= frame)]

    def set_mark(self, frame, instrumental):
        self.marks[frame] = instrumental
        previous = None
        for key in sorted(self.marks):
            if self.marks[key] == previous:
                del self.marks[key]
            else:
                previous = self.marks[key]

    def render_clip(self, clip):
        source = self.bank[clip.asset].data[frames(clip.trim_in):frames(clip.trim_out)]
        target = max(1, frames(clip.duration))
        if abs(len(source) - target) <= 1 and clip.pitch == 0:
            return source
        key = (clip.asset, frames(clip.trim_in), frames(clip.trim_out), target, clip.pitch)
        if key not in self.cache:
            with TemporaryDirectory() as work:
                inp, out = Path(work) / 'in.wav', Path(work) / 'out.wav'
                write_wav(inp, source)
                run(['rubberband', '-q', '-3', '-D', str(target / RATE),
                     '-p', str(clip.pitch), str(inp), str(out)])
                result = decode(out)[:target]
            if len(result) < target:
                result = np.pad(result, ((0, target - len(result)), (0, 0)))
            if len(self.cache) >= 48:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = result
        return self.cache[key]

    def mix(self, start, size):
        end = start + size
        out = np.zeros((size, 2), np.float32)
        if self.song and start < len(self.song.data):
            stop = min(end, len(self.song.data))
            original = self.song.data[start:stop]
            out[:len(original)] = original
            if self.stem:
                # Crossfade each switch without moving either track in time.
                target = self.instrumental_at(start)
                pos = np.arange(start, stop)
                blend = np.full(len(pos), float(target), np.float32)
                prior = False
                for mark, mode in sorted(self.marks.items()):
                    if mark >= stop:
                        break
                    if mark >= start:
                        blend[mark-start:] = mode
                    if mark > 0 and mark + FADE > start:
                        a, b = max(mark, start), min(mark + FADE, stop)
                        w = (pos[a-start:b-start] - mark) / FADE
                        blend[a-start:b-start] = float(prior) + (float(mode) - float(prior)) * w
                    prior = mode
                if blend.any():
                    stem = self.stem.data[start:stop]
                    out[:len(original)] *= (1 - blend[:, None])
                    out[:len(stem)] += stem * blend[:len(stem), None]
            out[:len(original)] *= 10 ** (self.music_db / 20)
        for clip in self.clips:
            offset = frames(clip.start)
            a, b = max(start, offset), min(end, offset + frames(clip.duration))
            if a >= b:
                continue
            data = self.render_clip(clip)
            local = a - offset
            chunk = data[local:b - offset]
            indices = np.arange(local, local + len(chunk))
            envelope = np.minimum(np.minimum(indices + 1, len(data) - indices) / 88., 1.)
            out[a-start:a-start+len(chunk)] += chunk * (envelope * 10 ** (clip.gain / 20))[:, None]
        return out

    def export(self, path, progress=lambda value: None):
        if not self.length:
            raise ValueError('Добавьте музыку или фразу')
        with atomic_path(path) as tmp:
            with wave.open(str(tmp), 'wb') as out:
                out.setparams((2, 2, RATE, 0, 'NONE', ''))
                for start in range(0, self.length, RATE):
                    out.writeframesraw(pcm(self.mix(start, min(RATE, self.length-start))))
                    progress(int(100 * min(start + RATE, self.length) / self.length))

    def save(self, path):
        manifest = dict(version=1, title=self.title, music_db=self.music_db, bpm=self.bpm,
                        marks=sorted(self.marks.items()), clips=[asdict(c) for c in self.clips],
                        bank=list(self.bank), stem_kind=self.stem_kind, names={})
        with atomic_path(path) as tmp, zipfile.ZipFile(tmp, 'w', allowZip64=True) as archive:
            for key, asset in [('song', self.song), ('stem', self.stem), *self.bank.items()]:
                if asset is not None:
                    manifest['names'][key] = asset.name
                    with archive.open('audio/' + key + '.npy', 'w', force_zip64=True) as dest:
                        np.lib.format.write_array(dest, asset.data, allow_pickle=False)
            archive.writestr('project.json', json.dumps(manifest, ensure_ascii=False))

    @classmethod
    def load(cls, path):
        p = cls()
        with zipfile.ZipFile(path) as archive:
            m = json.loads(archive.read('project.json'))
            if m.get('version') != 1:
                raise ValueError('Версия проекта не поддерживается')
            def read_asset(key):
                with archive.open('audio/' + key + '.npy') as src:
                    return Asset(m['names'][key], np.lib.format.read_array(src, allow_pickle=False))
            p.song = read_asset('song') if 'song' in m['names'] else None
            p.stem = read_asset('stem') if 'stem' in m['names'] else None
            p.bank = {k: read_asset(k) for k in m['bank']}
        p.title, p.stem_kind = m['title'], m['stem_kind']
        p.bpm, p.music_db = float(m['bpm']), float(m['music_db'])
        p.marks = {int(t): bool(value) for t, value in m['marks']}
        p.clips = [Clip(**row) for row in m['clips']]
        if (0 not in p.marks or min(p.marks) < 0 or not 30 <= p.bpm <= 300 or
                not -60 <= p.music_db <= 12 or (not p.stem and any(p.marks.values()))):
            raise ValueError('Некорректные параметры проекта')
        for c in p.clips:
            if not (c.asset in p.bank and 0 <= c.trim_in < c.trim_out <= p.bank[c.asset].seconds + 1e-8
                    and frames(c.trim_out) > frames(c.trim_in) and math.isfinite(c.start)
                    and c.start >= 0 and math.isfinite(c.duration) and frames(c.duration) >= 1
                    and -60 <= c.gain <= 12 and -24 <= c.pitch <= 24):
                raise ValueError('Некорректный клип в проекте')
            p.render_clip(c)
        return p


@contextmanager
def atomic_path(path):
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, prefix='.' + path.name + '-', delete=False) as f:
        tmp = Path(f.name)
    try:
        yield tmp
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def fast_stem(asset, progress):
    """Spectral mid/side attenuation. Keep bass and diffuse stereo content."""
    data = asset.data
    n, hop = 2048, 512
    window = np.hanning(n + 1)[:-1].astype(np.float32)
    padded = np.pad(data, ((n//2, n), (0, 0)))
    signal = np.zeros_like(padded)
    norm = np.zeros(len(padded), np.float32)
    freq = np.fft.rfftfreq(n, 1 / RATE)
    band = np.clip((freq - 110) / 120, 0, 1) * np.clip((9600 - freq) / 2600, 0, 1)
    # A mono input has no spatial information to distinguish voice from instruments.
    probe = data[::max(1, len(data) // 20000)]
    if np.mean((probe[:, 0] - probe[:, 1])**2) < max(1e-12, .0001 * np.mean(probe**2)):
        raise ValueError('У этой записи совпадают левый и правый каналы. Выберите нейросетевое разделение или загрузите готовый минус.')
    starts = np.arange(0, len(padded)-n+1, hop)
    for base in range(0, len(starts), 48):
        batch = starts[base:base+48]
        indices = batch[:, None] + np.arange(n)
        spec = np.fft.rfft(padded[indices] * window[None, :, None], axis=1)
        mid = (spec[:, :, 0] + spec[:, :, 1]) * .5
        side = (spec[:, :, 0] - spec[:, :, 1]) * .5
        ratio = np.minimum(1, np.abs(side) / (np.abs(mid) + 1e-8))
        mid *= 1 - .97 * band * (1 - ratio)**2
        spec[:, :, 0], spec[:, :, 1] = mid + side, mid - side
        blocks = np.fft.irfft(spec, n=n, axis=1) * window[None, :, None]
        for offset, block in zip(batch, blocks):
            signal[offset:offset+n] += block
            norm[offset:offset+n] += window**2
        progress(round(100 * (base + len(batch)) / len(starts)))
    out = signal[n//2:n//2+len(data)] / np.maximum(norm[n//2:n//2+len(data), None], 1e-8)
    return Asset('Стереофильтр', out)
