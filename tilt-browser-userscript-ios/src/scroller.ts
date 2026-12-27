const REFRESH_MS = 500;
const TOUCH_SETTLE_MS = 150;

function parentOf(element: Element): Element | null {
  if (element.assignedSlot) return element.assignedSlot;
  if (element.parentElement) return element.parentElement;
  const root = element.getRootNode();
  return root instanceof ShadowRoot ? root.host : null;
}

function elementAtCentre(): Element | null {
  let element = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
  while (element?.shadowRoot) {
    const inner = element.shadowRoot.elementFromPoint(innerWidth / 2, innerHeight / 2);
    if (!inner || inner === element) break;
    element = inner;
  }
  return element;
}

/** Visible vertical scroll containers around an element, innermost first, without the page. */
function containersAround(start: Element | null): Element[] {
  const found: Element[] = [];
  for (let element = start; element; element = parentOf(element)) {
    if (element === document.body || element === document.documentElement) break;
    if (element.scrollHeight <= element.clientHeight + 1) continue;
    if (!/auto|scroll|overlay/.test(getComputedStyle(element).overflowY)) continue;
    const box = element.getBoundingClientRect();
    if (box.bottom > 0 && box.top < innerHeight) found.push(element);
  }
  return found;
}

/** Sites lock the page behind dialogs with overflow: hidden, which scripts could still scroll. */
function pageIsLocked(): boolean {
  const html = getComputedStyle(document.documentElement).overflowY;
  const overflow =
    html === "visible" && document.body ? getComputedStyle(document.body).overflowY : html;
  return overflow === "hidden" || overflow === "clip";
}

function canMove(element: Element, direction: number): boolean {
  return direction < 0
    ? element.scrollTop > 0
    : element.scrollTop + element.clientHeight < element.scrollHeight - 1;
}

/** Applies scroll distances to the right container and stays out of the way of touches. */
export class Scroller {
  private touched: Element | null = null;
  private targets: Element[] = [];
  private refreshAt = 0;
  private remainder = 0;
  private fingerDown = false;
  private settling = false;
  private settleTimer = 0;
  private readonly isOwnUi: (event: Event) => boolean;

  constructor(isOwnUi: (event: Event) => boolean) {
    this.isOwnUi = isOwnUi;
  }

  start(): void {
    addEventListener("touchstart", this.onTouchStart, { capture: true, passive: true });
    addEventListener("touchend", this.onTouchEnd, { capture: true, passive: true });
    addEventListener("touchcancel", this.onTouchEnd, { capture: true, passive: true });
    addEventListener("scroll", this.onScroll, { capture: true, passive: true });
  }

  stop(): void {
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

  move(distance: number, now: number): void {
    if (this.fingerDown || this.settling) {
      this.remainder = 0;
      return;
    }
    if (now >= this.refreshAt) {
      this.targets = this.findTargets();
      this.refreshAt = now + REFRESH_MS;
    }
    // Scroll positions can round to whole pixels, so carry the fraction to the next frame.
    this.remainder += distance;
    const whole = Math.trunc(this.remainder);
    if (whole === 0) return;
    this.remainder -= whole;
    const target = this.targets.find((element) => canMove(element, whole));
    target?.scrollBy({ top: whole, behavior: "instant" });
  }

  private findTargets(): Element[] {
    const touched = this.touched?.isConnected ? containersAround(this.touched) : [];
    // Without a touch to go by, ignore small widgets that merely pass the middle of the screen.
    const central = containersAround(elementAtCentre()).filter(
      (element) => element.clientHeight >= innerHeight / 2,
    );
    const page = document.scrollingElement;
    return [...new Set([...touched, ...central, ...(page && !pageIsLocked() ? [page] : [])])];
  }

  private onTouchStart = (event: Event): void => {
    this.fingerDown = true;
    clearTimeout(this.settleTimer);
    const target = event.composedPath()[0];
    if (!(target instanceof Element)) return;
    // If the page removes this element mid-touch, touchend never reaches window.
    target.addEventListener("touchend", this.onTouchEnd, { once: true, passive: true });
    target.addEventListener("touchcancel", this.onTouchEnd, { once: true, passive: true });
    if (this.isOwnUi(event)) return;
    this.touched = target;
    this.refreshAt = 0;
  };

  private onTouchEnd = (event: Event): void => {
    if ((event as TouchEvent).touches?.length) return;
    this.fingerDown = false;
    this.settle();
  };

  // Scrolling now would cut off the momentum of a flick, so wait for scroll events to stop.
  private onScroll = (): void => {
    if (this.settling) this.settle();
  };

  private settle(): void {
    this.settling = true;
    clearTimeout(this.settleTimer);
    this.settleTimer = setTimeout(() => (this.settling = false), TOUCH_SETTLE_MS);
  }
}
