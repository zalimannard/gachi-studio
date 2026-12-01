"""Queued SDL audio. The playhead follows consumed frames, including after seek."""
from ctypes import (CDLL, Structure, POINTER, byref, c_char_p, c_int, c_uint8,
                    c_uint16, c_uint32, c_void_p)
from ctypes.util import find_library

from gi.repository import GLib
from audio import RATE, pcm


class Spec(Structure):
    _fields_ = [('freq', c_int), ('format', c_uint16), ('channels', c_uint8),
                ('silence', c_uint8), ('samples', c_uint16), ('padding', c_uint16),
                ('size', c_uint32), ('callback', c_void_p), ('userdata', c_void_p)]


class Player:
    def __init__(self, tick, stopped, failed):
        self.tick, self.stopped, self.failed = tick, stopped, failed
        self.sdl = None
        self.device = 0
        self.running = False
        self.timer = 0

    def open(self):
        if self.device:
            return
        path = find_library('SDL2-2.0') or find_library('SDL2')
        if not path:
            raise RuntimeError('Для воспроизведения установите sdl2-compat.')
        sdl = self.sdl = CDLL(path)
        sdl.SDL_GetError.restype = c_char_p
        sdl.SDL_OpenAudioDevice.argtypes = [c_char_p, c_int, POINTER(Spec), POINTER(Spec), c_int]
        sdl.SDL_OpenAudioDevice.restype = c_uint32
        sdl.SDL_QueueAudio.argtypes = [c_uint32, c_void_p, c_uint32]
        sdl.SDL_GetQueuedAudioSize.restype = c_uint32
        if sdl.SDL_InitSubSystem(0x10):
            raise RuntimeError(sdl.SDL_GetError().decode(errors='replace'))
        wanted = Spec(freq=RATE, format=0x8010, channels=2, samples=512)
        self.device = sdl.SDL_OpenAudioDevice(None, 0, byref(wanted), None, 0)
        if not self.device:
            raise RuntimeError('Устройство вывода недоступно. ' + sdl.SDL_GetError().decode(errors='replace'))

    def position(self):
        if self.running:
            return max(self.origin, self.written - self.sdl.SDL_GetQueuedAudioSize(self.device)//4)
        return 0

    def play(self, start, end, render):
        self.stop()
        self.open()
        if start >= end:
            return
        self.origin = self.written = start
        self.end, self.render = end, render
        self.running = True
        self.pump()
        if self.running:
            self.sdl.SDL_PauseAudioDevice(self.device, 0)
            self.timer = GLib.timeout_add(12, self.pump)

    def pump(self):
        try:
            pos = self.position()
            while self.written < self.end and self.written - pos < 4096:
                size = min(1024, self.end - self.written)
                raw = pcm(self.render(self.written, size))
                if self.sdl.SDL_QueueAudio(self.device, raw, len(raw)):
                    raise RuntimeError(self.sdl.SDL_GetError().decode(errors='replace'))
                self.written += size
            self.tick(pos)
            if pos >= self.end:
                self.stop()
        except Exception as exc:
            self.stop()
            self.failed(str(exc))
        return self.running

    def stop(self):
        if self.running:
            pos = self.position()
            if self.timer:
                GLib.source_remove(self.timer)
                self.timer = 0
            self.sdl.SDL_PauseAudioDevice(self.device, 1)
            self.sdl.SDL_ClearQueuedAudio(self.device)
            self.running = False
            self.tick(pos)
            self.stopped()

    def close(self):
        self.stop()
        if self.device:
            self.sdl.SDL_CloseAudioDevice(self.device)
            self.device = 0
