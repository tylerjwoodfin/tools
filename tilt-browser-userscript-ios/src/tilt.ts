const RAD = Math.PI / 180;

export interface SpeedSettings {
  deadZone: number; // degrees
  sensitivity: number;
  maxSpeed: number; // px/s
}

/**
 * How far the screen is tipped up, in degrees: 0 is flat on a table, 90 is upright,
 * over 90 is held overhead. Works from the direction of gravity because beta and gamma
 * jump when the phone passes vertical, which is routine in landscape.
 *
 * screenAngle follows window.orientation: 90 is the phone turned counterclockwise.
 * Returns null when the phone is rolled mostly onto its side, such as mid-rotation.
 */
export function screenPitch(beta: number, gamma: number, screenAngle: number): number | null {
  const b = beta * RAD;
  const g = gamma * RAD;
  const a = screenAngle * RAD;
  // World "up" in device axes: x right, y top, z out of the screen.
  const x = -Math.cos(b) * Math.sin(g);
  const y = Math.sin(b);
  const z = Math.cos(b) * Math.cos(g);
  const up = x * Math.sin(a) + y * Math.cos(a);
  const sideways = x * Math.cos(a) - y * Math.sin(a);
  if (Math.abs(sideways) > Math.hypot(up, z)) return null;
  return Math.atan2(up, z) / RAD;
}

/** Signed difference from `from` to `to`, in -180..180. */
export function angleBetween(from: number, to: number): number {
  return ((((to - from + 180) % 360) + 360) % 360) - 180;
}

/** Scroll speed in px/s. Tilting forward (pitch below neutral) is positive: scroll down. */
export function scrollSpeed(pitch: number, neutral: number, settings: SpeedSettings): number {
  const forward = angleBetween(pitch, neutral);
  const past = Math.abs(forward) - settings.deadZone;
  if (past <= 0) return 0;
  return Math.sign(forward) * Math.min(settings.maxSpeed, settings.sensitivity * past ** 1.5);
}
