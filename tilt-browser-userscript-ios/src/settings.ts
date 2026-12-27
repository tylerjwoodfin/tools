import type { SpeedSettings } from "./tilt.ts";

declare const GM: {
  getValue(key: string): Promise<unknown>;
  setValue(key: string, value: unknown): Promise<unknown>;
};

export interface Neutral {
  pitch: number;
  at: number; // Date.now()
}

export const DEFAULTS: SpeedSettings = { deadZone: 5, sensitivity: 8, maxSpeed: 1200 };

const siteKey = `site:${location.hostname}`;

/** Defaults, or the values chosen with the sliders that versions before 0.3 had. */
export async function loadSettings(): Promise<SpeedSettings> {
  const saved = ((await GM.getValue("settings")) ?? {}) as Partial<SpeedSettings>;
  const settings = { ...DEFAULTS };
  for (const key of Object.keys(DEFAULTS) as (keyof SpeedSettings)[]) {
    const value = saved[key];
    if (typeof value === "number") settings[key] = value;
  }
  return settings;
}

export async function loadNeutral(): Promise<Neutral | null> {
  const saved = (await GM.getValue("neutral")) as Partial<Neutral> | null | undefined;
  return typeof saved?.pitch === "number" && typeof saved.at === "number"
    ? { pitch: saved.pitch, at: saved.at }
    : null;
}

export const loadSiteOn = async () => (await GM.getValue(siteKey)) === true;
export const saveNeutral = (neutral: Neutral) => GM.setValue("neutral", neutral);
export const saveSiteOn = (on: boolean) => GM.setValue(siteKey, on);
