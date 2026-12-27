import { saveNeutral, type Neutral } from "./settings.ts";
import type { Scroller } from "./scroller.ts";
import { angleBetween, screenPitch, scrollSpeed, type SpeedSettings } from "./tilt.ts";

const SMOOTHING_MS = 100;
const NEUTRAL_DELAY_MS = 300;
const NEUTRAL_LIFETIME_MS = 30 * 60 * 1000;
const STALE_MS = 500;
const MAX_FRAME_MS = 50;

function screenAngle(): number {
  return window.orientation ?? screen.orientation?.angle ?? 0;
}

/** Turns motion events into scrolling. Listens to the sensor only between start and stop. */
export class Motion {
  private running = false;
  private pitch: number | null = null;
  private angle = 0;
  private lastEventAt = 0;
  private startedAt = 0;
  private frame = 0;
  private lastFrameAt = 0;

  private readonly settings: SpeedSettings;
  private neutral: Neutral | null;
  private readonly scroller: Scroller;

  constructor(settings: SpeedSettings, neutral: Neutral | null, scroller: Scroller) {
    this.settings = settings;
    this.neutral = neutral;
    this.scroller = scroller;
  }

  start(): void {
    if (this.running) return;
    this.running = true;
    this.pitch = null;
    this.startedAt = this.lastEventAt = performance.now();
    // Following a link keeps the resting position. Coming back later takes a new one.
    if (this.neutral && Date.now() - this.neutral.at > NEUTRAL_LIFETIME_MS) this.neutral = null;
    addEventListener("deviceorientation", this.onOrientation);
    this.scroller.start();
  }

  stop(): void {
    if (!this.running) return;
    this.running = false;
    removeEventListener("deviceorientation", this.onOrientation);
    cancelAnimationFrame(this.frame);
    this.frame = 0;
    this.scroller.stop();
  }

  /** Takes the phone's position at the next start as the resting one. */
  clearNeutral(): void {
    this.neutral = null;
  }

  private onOrientation = (event: DeviceOrientationEvent): void => {
    if (event.beta === null || event.gamma === null) return;
    const now = performance.now();
    const elapsed = now - this.lastEventAt;
    this.lastEventAt = now;

    const angle = screenAngle();
    const raw = screenPitch(event.beta, event.gamma, angle);
    if (raw === null || this.pitch === null || angle !== this.angle) {
      this.pitch = raw;
    } else {
      this.pitch += angleBetween(this.pitch, raw) * (1 - Math.exp(-elapsed / SMOOTHING_MS));
    }
    this.angle = angle;

    if (!this.neutral && this.pitch !== null && now - this.startedAt >= NEUTRAL_DELAY_MS) {
      this.neutral = { pitch: this.pitch, at: Date.now() };
      void saveNeutral(this.neutral);
    }
    if (!this.frame && this.speed(now) !== 0) {
      this.lastFrameAt = now;
      this.frame = requestAnimationFrame(this.onFrame);
    }
  };

  // Runs only while there is something to scroll.
  private onFrame = (): void => {
    const now = performance.now();
    const speed = this.speed(now);
    if (speed === 0) {
      this.frame = 0;
      return;
    }
    const elapsed = Math.min(now - this.lastFrameAt, MAX_FRAME_MS);
    this.lastFrameAt = now;
    this.scroller.move((speed * elapsed) / 1000, now);
    this.frame = requestAnimationFrame(this.onFrame);
  };

  private speed(now: number): number {
    if (this.pitch === null || !this.neutral || now - this.lastEventAt > STALE_MS) return 0;
    return scrollSpeed(this.pitch, this.neutral.pitch, this.settings);
  }
}
