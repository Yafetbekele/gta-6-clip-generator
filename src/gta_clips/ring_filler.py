"""Generate original "ball escaping spinning rings" background footage for the filler test.

A ball bounces under gravity inside a stack of concentric rings. Each ring spins and has one
gap; when the ball slips through a gap, that ring shatters and the next one out becomes the wall.
When every ring is gone a new round starts in new colours. Everything is drawn here with numpy and
piped to FFmpeg, so the footage is our own: nothing is downloaded and nothing can be claimed.

    python -m gta_clips.ring_filler out.mp4 --minutes 10
    gta-clips filler add ring_escape out.mp4

The frame is 1080 x 864, the size the filler panel uses, at 30 fps. A seed makes it repeatable.
"""

import argparse
import math
import subprocess

import numpy as np

from .download import ffmpeg_binary

WIDTH, HEIGHT, FPS = 1080, 864, 30
CENTER = np.array([WIDTH / 2, HEIGHT / 2])
RINGS = 10
INNER, OUTER = 120.0, 410.0
THICKNESS = 9.0
GAP = math.radians(48)
BALL = 15.0
GRAVITY = 1100.0
MIN_SPEED, MAX_SPEED = 700.0, 1500.0
SUBSTEPS = 6
BACKGROUND = np.array([10, 10, 18], dtype=np.float32)


def hsv(h: float, s: float = 0.85, v: float = 1.0) -> np.ndarray:
    i = int(h * 6) % 6
    f = h * 6 - int(h * 6)
    p, q, t = v * (1 - s), v * (1 - f * s), v * (1 - (1 - f) * s)
    r, g, b = [(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)][i]
    return np.array([r, g, b], dtype=np.float32) * 255


class Scene:
    def __init__(self, seed: int):
        self.rng = np.random.default_rng(seed)
        ys, xs = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)
        dx, dy = xs - CENTER[0], ys - CENTER[1]
        radius = np.hypot(dx, dy)
        angle = np.arctan2(dy, dx)
        self.radii = np.linspace(INNER, OUTER, RINGS)
        # Per ring, only the pixels of its band: index, angle and anti-aliased coverage.
        self.bands = []
        for r in self.radii:
            coverage = np.clip(THICKNESS / 2 + 0.75 - np.abs(radius - r), 0, 1)
            index = np.flatnonzero(coverage > 0)
            self.bands.append((index, angle.flat[index], coverage.flat[index], r))
        self.trail = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
        self.particles = np.zeros((0, 7), dtype=np.float32)  # x, y, vx, vy, r, g, b
        self.round = 0
        self.start_round()

    def start_round(self):
        self.hue = (0.13 * self.round) % 1.0
        self.alive = [True] * RINGS
        self.spin = [(0.7 + 0.09 * i) * (1 if i % 2 == 0 else -1) for i in range(RINGS)]
        self.rotation = list(self.rng.uniform(0, 2 * math.pi, RINGS))
        self.pos = CENTER + self.rng.uniform(-30, 30, 2)
        direction = self.rng.uniform(0, 2 * math.pi)
        self.vel = np.array([math.cos(direction), math.sin(direction)]) * 800.0
        self.round += 1

    def current(self) -> int | None:
        return next((i for i, alive in enumerate(self.alive) if alive), None)

    def in_gap(self, ring: int, angle: float) -> bool:
        return (angle - self.rotation[ring]) % (2 * math.pi) < GAP

    def shatter(self, ring: int):
        r = self.radii[ring]
        count = 140
        theta = self.rng.uniform(0, 2 * math.pi, count)
        speed = self.rng.uniform(150, 520, count)
        colour = hsv((self.hue + ring * 0.07) % 1.0)
        pieces = np.column_stack([CENTER[0] + r * np.cos(theta), CENTER[1] + r * np.sin(theta),
                                  speed * np.cos(theta), speed * np.sin(theta),
                                  np.tile(colour, (count, 1))]).astype(np.float32)
        self.particles = np.vstack([self.particles, pieces])
        self.alive[ring] = False

    def step(self, dt: float):
        for i in range(RINGS):
            self.rotation[i] += self.spin[i] * dt
        self.vel[1] += GRAVITY * dt
        self.pos = self.pos + self.vel * dt
        ring = self.current()
        if ring is None:
            if np.any(np.abs(self.pos - CENTER) > [WIDTH / 2 + 60, HEIGHT / 2 + 60]):
                self.start_round()
            return
        offset = self.pos - CENTER
        distance = float(np.hypot(*offset))
        wall = self.radii[ring] - THICKNESS / 2 - BALL
        if distance <= wall:
            return
        angle = math.atan2(offset[1], offset[0])
        if self.in_gap(ring, angle):
            if distance > self.radii[ring] + THICKNESS / 2 + BALL:
                self.shatter(ring)
            return
        # Bounce off the ring, keep the ball lively, and nudge it along the spin.
        normal = offset / distance
        self.vel = self.vel - 2 * float(self.vel @ normal) * normal
        tangent = np.array([-normal[1], normal[0]])
        self.vel = self.vel + tangent * self.spin[ring] * 60
        speed = float(np.hypot(*self.vel))
        self.vel = self.vel / speed * min(MAX_SPEED, max(MIN_SPEED, speed * 1.02))
        self.pos = CENTER + normal * wall

    def draw_disc(self, layer: np.ndarray, x: float, y: float, radius: float, colour: np.ndarray):
        x0, x1 = max(int(x - radius - 2), 0), min(int(x + radius + 3), WIDTH)
        y0, y1 = max(int(y - radius - 2), 0), min(int(y + radius + 3), HEIGHT)
        if x0 >= x1 or y0 >= y1:
            return
        ys, xs = np.mgrid[y0:y1, x0:x1]
        cover = np.clip(radius + 0.5 - np.hypot(xs - x, ys - y), 0, 1)[..., None]
        patch = layer[y0:y1, x0:x1]
        np.maximum(patch, colour * cover, out=patch)

    def frame(self) -> bytes:
        dt = 1 / FPS
        for _ in range(SUBSTEPS):
            self.step(dt / SUBSTEPS)
        image = np.empty((HEIGHT, WIDTH, 3), dtype=np.float32)
        image[:] = BACKGROUND
        flat = image.reshape(-1, 3)
        for i, (index, angle, coverage, r) in enumerate(self.bands):
            if not self.alive[i]:
                continue
            # Soft edges at the gap, measured along the ring in pixels.
            into = (angle - self.rotation[i]) % (2 * math.pi)
            edge = np.minimum(into, GAP - into) * r
            visible = coverage * np.where(into < GAP, np.clip(-edge + 0.5, 0, 1), 1.0)
            colour = hsv((self.hue + i * 0.07) % 1.0)
            flat[index] = np.maximum(flat[index], colour * visible[:, None])
        # Fading trail behind the ball.
        self.trail *= 0.86
        ball_colour = hsv((self.hue + 0.5) % 1.0, 0.35, 1.0)
        self.draw_disc(self.trail, *self.pos, BALL * 0.8, ball_colour * 0.55)
        np.maximum(image, self.trail, out=image)
        if len(self.particles):
            p = self.particles
            p[:, 0:2] += p[:, 2:4] / FPS
            p[:, 3] += GRAVITY * 0.6 / FPS
            p[:, 4:7] *= 0.95
            keep = (p[:, 4:7].max(axis=1) > 8) & (p[:, 0] > -10) & (p[:, 0] < WIDTH + 10) & (p[:, 1] < HEIGHT + 10)
            self.particles = p[keep]
            for x, y, _, _, r, g, b in self.particles:
                self.draw_disc(image, x, y, 3.0, np.array([r, g, b], dtype=np.float32))
        self.draw_disc(image, *self.pos, BALL, np.array([255, 255, 255], dtype=np.float32))
        return np.clip(image, 0, 255).astype(np.uint8).tobytes()


def render(target: str, minutes: float, seed: int = 7):
    frames = int(minutes * 60 * FPS)
    command = [ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-",
               "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-g", "60",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", target]
    scene = Scene(seed)
    with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
        for _ in range(frames):
            encoder.stdin.write(scene.frame())
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise RuntimeError("FFmpeg failed while encoding the ring filler")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target")
    parser.add_argument("--minutes", type=float, default=10)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    render(args.target, args.minutes, args.seed)


if __name__ == "__main__":
    main()
