import numpy as np

from audio import Asset, Project, RATE, frames
from pack import stock


def demo():
    p = Project()
    p.title = 'Club rehearsal'
    p.bank = stock()
    p.bpm = 120
    length = frames(16)
    rhythm = np.zeros((length, 2), np.float32)
    rng = np.random.default_rng(42)
    def place(at, data, pan=(1., 1.)):
        pos = frames(at)
        chunk = data[:length-pos]
        rhythm[pos:pos+len(chunk)] += chunk[:, None] * np.array(pan)
    def clock(seconds):
        return np.arange(frames(seconds)) / RATE
    t = clock(.36)
    kick = .44 * np.sin(2*np.pi*(44*t + 1.9*(1-np.exp(-43*t)))) * np.exp(-13*t)
    t = clock(.14)
    snare = (.13*rng.normal(size=len(t)) + .15*np.sin(2*np.pi*182*t))*np.exp(-27*t)
    for beat in range(32):
        place(beat*.5, kick)
        if beat % 2:
            place(beat*.5, snare)
        for half in range(2):
            t = clock(.09)
            noise = np.diff(rng.normal(size=len(t)+1))
            place(beat*.5+half*.25, .055*noise*np.exp(-56*t), (.5, 1) if half else (1, .6))
        for sub in range(2):
            note = [41, 41, 44, 39][beat//4 % 4] + [0, 7, 0, 12][(beat*2+sub)%4]
            t = clock(.22)
            phase = 2*np.pi*440*(2**((note-69)/12))*t
            env = np.minimum(t*230, 1)*np.exp(-15*t)*np.minimum((t[-1]-t)*90, 1)
            place(beat*.5 + sub*.25, (.19*np.sin(phase)+.055*np.sin(2*phase))*env, (.95, .82))
    original = rhythm.copy()
    for at, key in [(0.125, 'gachi-55981'), (8.125, 'gachi-55981'), (14.25, 'gachi-55975')]:
        vox = p.bank[key].data * .65
        original[frames(at):frames(at)+len(vox)] += vox
    p.song, p.stem = Asset('Club rehearsal', original), Asset('Инструментал', rhythm)
    p.stem_kind = 'Готовый минус'
    p.marks = {0: False, frames(8): True, frames(14): False}
    for key, pos in [('gachi-55975', 3.5), ('gachi-55976', 5.5), ('gachi-55979', 7.),
                     ('gachi-55982', 9.), ('gachi-55977', 10.75)]:
        p.add_clip(key, pos)
    return p
