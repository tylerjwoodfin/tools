// Styles are set through element.style because strict sites block <style> tags (CSP).
export class ToggleButton {
  readonly host = document.createElement("div");
  private readonly button = document.createElement("button");

  constructor(onTap: () => void) {
    this.host.id = "tilt-scroll";
    Object.assign(this.host.style, {
      all: "initial",
      position: "fixed",
      right: "12px",
      bottom: "calc(12px + env(safe-area-inset-bottom))",
      zIndex: "2147483647",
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
      touchAction: "manipulation", // Off and on again is a double tap, which would zoom.
    });
    this.button.textContent = "⇅";
    this.button.setAttribute("aria-label", "Tilt Scroll");
    this.button.addEventListener("click", onTap);
    this.host.attachShadow({ mode: "open" }).append(this.button);
    this.show(false);
  }

  show(on: boolean): void {
    this.button.setAttribute("aria-pressed", String(on));
    this.button.style.background = on ? "#0a6fdb" : "#48484a";
    this.button.style.opacity = on ? "0.9" : "0.45";
  }
}
