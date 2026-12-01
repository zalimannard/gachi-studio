"""Original recordings bundled with the editor. Existing projects embed their own audio."""
from pathlib import Path

from audio import Asset, decode

PAGE = 'https://zvukipro.com/nevsem/2915-zvuki-gachimuchi.html'
SOUNDS = {
    'gachi-55975': ('Boy next door', 'boy-next-door.mp3'),
    'gachi-55976': ('That’s amazing', 'thats-amazing.mp3'),
    'gachi-55977': ('Welcome to the club, buddy', 'welcome-to-the-club.mp3'),
    'gachi-55979': ('Attention', 'attention.mp3'),
    'gachi-55981': ('Billy · 1, 2, 3', 'billy-one-two-three.mp3'),
    'gachi-55982': ('Come on, college boy', 'come-on-college-boy.mp3'),
}


def stock():
    folder = Path(__file__).parent / 'assets'
    return {key: Asset(name, decode(folder / filename)) for key, (name, filename) in SOUNDS.items()}
