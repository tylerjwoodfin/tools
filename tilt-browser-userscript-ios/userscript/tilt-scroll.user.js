// ==UserScript==
// @name         Tilt Scroll
// @description  Scroll by tilting your iPhone. Off until you turn it on for a site.
// @version      0.3.0
// @match        *://*/*
// @inject-into  content
// @run-at       document-end
// @noframes
// @grant        GM.getValue
// @grant        GM.setValue
// ==/UserScript==
// Generated from src/ by "npm run build". Do not edit.
(() => {
  // src/button.ts
  var ToggleButton = class {
    host = document.createElement("div");
    button = document.createElement("button");
    constructor(onTap) {
      this.host.id = "tilt-scroll";
      Object.assign(this.host.style, {
        all: "initial",
        position: "fixed",
        right: "12px",
        bottom: "calc(12px + env(safe-area-inset-bottom))",
        zIndex: "2147483647"
      });
      Object.assign(this.button.style, {
        display: "block",
        width: "44px",
        height: "44px",
        padding: "0",
        border: "0",
        borderRadius: "22px",
        color: "#fff",
        font: "600 20px -apple-system, system-ui, sans-serif",
        boxShadow: "0 2px 8px rgba(0, 0, 0, 0.3)",
        touchAction: "manipulation"
        // Off and on again is a double tap, which would zoom.
      });
      this.button.textContent = "⇅";
      this.button.setAttribute("aria-label", "Tilt Scroll");
      this.button.addEventListener("click", onTap);
      this.host.attachShadow({ mode: "open" }).append(this.button);
      this.show(false);
    }
    show(on) {
      this.button.setAttribute("aria-pressed", String(on));
      this.button.style.background = on ? "#0a6fdb" : "#48484a";
      this.button.style.opacity = on ? "0.9" : "0.45";
    }
  };

  // src/settings.ts
  var DEFAULTS = { deadZone: 5, sensitivity: 8, maxSpeed: 1200 };
  var siteKey = `site:${location.hostname}`;
  async function loadSettings() {
    const saved = await GM.getValue("settings") ?? {};
    const settings = { ...DEFAULTS };
    for (const key of Object.keys(DEFAULTS)) {
      const value = saved[key];
      if (typeof value === "number") settings[key] = value;
    }
    return settings;
  }
  async function loadNeutral() {
    const saved = await GM.getValue("neutral");
    return typeof saved?.pitch === "number" && typeof saved.at === "number" ? { pitch: saved.pitch, at: saved.at } : null;
  }
  var loadSiteOn = async () => await GM.getValue(siteKey) === true;
  var saveNeutral = (neutral) => GM.setValue("neutral", neutral);
  var saveSiteOn = (on) => GM.setValue(siteKey, on);

  // src/tilt.ts
  var RAD = Math.PI / 180;
  function screenPitch(beta, gamma, screenAngle2) {
    const b = beta * RAD;
    const g = gamma * RAD;
    const a = screenAngle2 * RAD;
    const x = -Math.cos(b) * Math.sin(g);
    const y = Math.sin(b);
    const z = Math.cos(b) * Math.cos(g);
    const up = x * Math.sin(a) + y * Math.cos(a);
    const sideways = x * Math.cos(a) - y * Math.sin(a);
    if (Math.abs(sideways) > Math.hypot(up, z)) return null;
    return Math.atan2(up, z) / RAD;
  }
  function angleBetween(from, to) {
    return ((to - from + 180) % 360 + 360) % 360 - 180;
  }
  function scrollSpeed(pitch, neutral, settings) {
    const forward = angleBetween(pitch, neutral);
    const past = Math.abs(forward) - settings.deadZone;
    if (past <= 0) return 0;
    return Math.sign(forward) * Math.min(settings.maxSpeed, settings.sensitivity * past ** 1.5);
  }

  // src/motion.ts
  var SMOOTHING_MS = 100;
  var NEUTRAL_DELAY_MS = 300;
  var NEUTRAL_LIFETIME_MS = 30 * 60 * 1e3;
  var STALE_MS = 500;
  var MAX_FRAME_MS = 50;
  function screenAngle() {
    return window.orientation ?? screen.orientation?.angle ?? 0;
  }
  var Motion = class {
    running = false;
    pitch = null;
    angle = 0;
    lastEventAt = 0;
    startedAt = 0;
    frame = 0;
    lastFrameAt = 0;
    settings;
    neutral;
    scroller;
    constructor(settings, neutral, scroller) {
      this.settings = settings;
      this.neutral = neutral;
      this.scroller = scroller;
    }
    start() {
      if (this.running) return;
      this.running = true;
      this.pitch = null;
      this.startedAt = this.lastEventAt = performance.now();
      if (this.neutral && Date.now() - this.neutral.at > NEUTRAL_LIFETIME_MS) this.neutral = null;
      addEventListener("deviceorientation", this.onOrientation);
      this.scroller.start();
    }
    stop() {
      if (!this.running) return;
      this.running = false;
      removeEventListener("deviceorientation", this.onOrientation);
      cancelAnimationFrame(this.frame);
      this.frame = 0;
      this.scroller.stop();
    }
    /** Takes the phone's position at the next start as the resting one. */
    clearNeutral() {
      this.neutral = null;
    }
    onOrientation = (event) => {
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
    onFrame = () => {
      const now = performance.now();
      const speed = this.speed(now);
      if (speed === 0) {
        this.frame = 0;
        return;
      }
      const elapsed = Math.min(now - this.lastFrameAt, MAX_FRAME_MS);
      this.lastFrameAt = now;
      this.scroller.move(speed * elapsed / 1e3, now);
      this.frame = requestAnimationFrame(this.onFrame);
    };
    speed(now) {
      if (this.pitch === null || !this.neutral || now - this.lastEventAt > STALE_MS) return 0;
      return scrollSpeed(this.pitch, this.neutral.pitch, this.settings);
    }
  };

  // src/scroller.ts
  var REFRESH_MS = 500;
  var TOUCH_SETTLE_MS = 150;
  function parentOf(element) {
    if (element.assignedSlot) return element.assignedSlot;
    if (element.parentElement) return element.parentElement;
    const root = element.getRootNode();
    return root instanceof ShadowRoot ? root.host : null;
  }
  function elementAtCentre() {
    let element = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
    while (element?.shadowRoot) {
      const inner = element.shadowRoot.elementFromPoint(innerWidth / 2, innerHeight / 2);
      if (!inner || inner === element) break;
      element = inner;
    }
    return element;
  }
  function containersAround(start) {
    const found = [];
    for (let element = start; element; element = parentOf(element)) {
      if (element === document.body || element === document.documentElement) break;
      if (element.scrollHeight <= element.clientHeight + 1) continue;
      if (!/auto|scroll|overlay/.test(getComputedStyle(element).overflowY)) continue;
      const box = element.getBoundingClientRect();
      if (box.bottom > 0 && box.top < innerHeight) found.push(element);
    }
    return found;
  }
  function pageIsLocked() {
    const html = getComputedStyle(document.documentElement).overflowY;
    const overflow = html === "visible" && document.body ? getComputedStyle(document.body).overflowY : html;
    return overflow === "hidden" || overflow === "clip";
  }
  function canMove(element, direction) {
    return direction < 0 ? element.scrollTop > 0 : element.scrollTop + element.clientHeight < element.scrollHeight - 1;
  }
  var Scroller = class {
    touched = null;
    targets = [];
    refreshAt = 0;
    remainder = 0;
    fingerDown = false;
    settling = false;
    settleTimer = 0;
    isOwnUi;
    constructor(isOwnUi) {
      this.isOwnUi = isOwnUi;
    }
    start() {
      addEventListener("touchstart", this.onTouchStart, { capture: true, passive: true });
      addEventListener("touchend", this.onTouchEnd, { capture: true, passive: true });
      addEventListener("touchcancel", this.onTouchEnd, { capture: true, passive: true });
      addEventListener("scroll", this.onScroll, { capture: true, passive: true });
    }
    stop() {
      removeEventListener("touchstart", this.onTouchStart, { capture: true });
      removeEventListener("touchend", this.onTouchEnd, { capture: true });
      removeEventListener("touchcancel", this.onTouchEnd, { capture: true });
      removeEventListener("scroll", this.onScroll, { capture: true });
      clearTimeout(this.settleTimer);
      this.fingerDown = false;
      this.settling = false;
      this.remainder = 0;
      this.refreshAt = 0;
    }
    move(distance, now) {
      if (this.fingerDown || this.settling) {
        this.remainder = 0;
        return;
      }
      if (now >= this.refreshAt) {
        this.targets = this.findTargets();
        this.refreshAt = now + REFRESH_MS;
      }
      this.remainder += distance;
      const whole = Math.trunc(this.remainder);
      if (whole === 0) return;
      this.remainder -= whole;
      const target = this.targets.find((element) => canMove(element, whole));
      target?.scrollBy({ top: whole, behavior: "instant" });
    }
    findTargets() {
      const touched = this.touched?.isConnected ? containersAround(this.touched) : [];
      const central = containersAround(elementAtCentre()).filter(
        (element) => element.clientHeight >= innerHeight / 2
      );
      const page = document.scrollingElement;
      return [.../* @__PURE__ */ new Set([...touched, ...central, ...page && !pageIsLocked() ? [page] : []])];
    }
    onTouchStart = (event) => {
      this.fingerDown = true;
      clearTimeout(this.settleTimer);
      const target = event.composedPath()[0];
      if (!(target instanceof Element)) return;
      target.addEventListener("touchend", this.onTouchEnd, { once: true, passive: true });
      target.addEventListener("touchcancel", this.onTouchEnd, { once: true, passive: true });
      if (this.isOwnUi(event)) return;
      this.touched = target;
      this.refreshAt = 0;
    };
    onTouchEnd = (event) => {
      if (event.touches?.length) return;
      this.fingerDown = false;
      this.settle();
    };
    // Scrolling now would cut off the momentum of a flick, so wait for scroll events to stop.
    onScroll = () => {
      if (this.settling) this.settle();
    };
    settle() {
      this.settling = true;
      clearTimeout(this.settleTimer);
      this.settleTimer = setTimeout(() => this.settling = false, TOUCH_SETTLE_MS);
    }
  };

  // src/main.ts
  async function requestPermission() {
    if (!isSecureContext || typeof DeviceOrientationEvent === "undefined") return false;
    const api = DeviceOrientationEvent;
    if (typeof api.requestPermission !== "function") return true;
    try {
      return await api.requestPermission() === "granted";
    } catch {
      return false;
    }
  }
  async function main() {
    const [settings, neutral, savedSiteOn] = await Promise.all([
      loadSettings(),
      loadNeutral(),
      loadSiteOn()
    ]);
    let on = false;
    let asking = false;
    const button = new ToggleButton(() => void onTap());
    const scroller = new Scroller((event) => event.composedPath().includes(button.host));
    const motion = new Motion(settings, neutral, scroller);
    function setOn(value) {
      on = value;
      button.show(on);
      syncMotion();
    }
    function syncMotion() {
      if (on && !document.hidden) motion.start();
      else motion.stop();
    }
    async function onTap() {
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
    if (savedSiteOn && await requestPermission() && !on && !asking) setOn(true);
  }
  void main();
})();
