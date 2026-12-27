import { ToggleButton } from "./button.ts";
import { Motion } from "./motion.ts";
import { Scroller } from "./scroller.ts";
import { loadNeutral, loadSettings, loadSiteOn, saveSiteOn } from "./settings.ts";

/**
 * Must be called synchronously from a tap to show the iOS prompt. Without a tap it
 * succeeds only if permission was already given to this site since Safari started.
 */
async function requestPermission(): Promise<boolean> {
  if (!isSecureContext || typeof DeviceOrientationEvent === "undefined") return false;
  const api = DeviceOrientationEvent as unknown as { requestPermission?(): Promise<string> };
  if (typeof api.requestPermission !== "function") return true;
  try {
    return (await api.requestPermission()) === "granted";
  } catch {
    return false;
  }
}

async function main(): Promise<void> {
  const [settings, neutral, savedSiteOn] = await Promise.all([
    loadSettings(),
    loadNeutral(),
    loadSiteOn(),
  ]);
  let on = false;
  let asking = false;

  const button = new ToggleButton(() => void onTap());
  const scroller = new Scroller((event) => event.composedPath().includes(button.host));
  const motion = new Motion(settings, neutral, scroller);

  function setOn(value: boolean): void {
    on = value;
    button.show(on);
    syncMotion();
  }

  function syncMotion(): void {
    if (on && !document.hidden) motion.start();
    else motion.stop();
  }

  async function onTap(): Promise<void> {
    if (asking) return;
    if (on) {
      setOn(false);
      void saveSiteOn(false);
      return;
    }
    asking = true;
    const granted = await requestPermission();
    asking = false;
    if (!granted) return;
    motion.clearNeutral();
    setOn(true);
    void saveSiteOn(true);
  }

  document.addEventListener("visibilitychange", syncMotion);
  addEventListener("pagehide", () => motion.stop());
  addEventListener("pageshow", syncMotion);
  document.documentElement.append(button.host);

  // After a reload or link, carry on where permission still holds. Otherwise stay off.
  if (savedSiteOn && (await requestPermission()) && !on && !asking) setOn(true);
}

void main();
