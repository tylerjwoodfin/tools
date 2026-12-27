// The simulator has no motion sensor and no scripted taps, so this fakes the sensor,
// the permission rule and GM storage. Everything else is real Safari.
const part = Number(new URLSearchParams(location.search).get("part") ?? 1);
if (part === 1) localStorage.clear();
let beta = 60;
let sensorOn = true;
let tapping = false;
let asked = 0;

window.GM = {
  getValue: async (key) => JSON.parse(localStorage.getItem(key) ?? "null") ?? undefined,
  setValue: async (key, value) => localStorage.setItem(key, JSON.stringify(value)),
};
DeviceOrientationEvent.requestPermission = () => {
  if (part === 3) return Promise.resolve("granted"); // Still remembered from part 2.
  if (!tapping) return Promise.reject(new DOMException("needs a tap", "NotAllowedError"));
  asked += 1;
  return Promise.resolve(part === 4 ? "denied" : "granted");
};
setInterval(() => {
  if (!sensorOn) return;
  dispatchEvent(Object.assign(new Event("deviceorientation"), { beta, gamma: 0 }));
}, 16);

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const lines = [];
const check = (name, ok, detail = "") => lines.push(`${ok ? "PASS" : "FAIL"} ${name} ${detail}`);
const root = () => document.querySelector("#tilt-scroll").shadowRoot;
const button = () => root().querySelector("button");
const isOn = () => button().getAttribute("aria-pressed") === "true";
const tap = (element, act = () => element.click()) => {
  tapping = true;
  act();
  tapping = false;
};
const touch = (type, element) =>
  element.dispatchEvent(new Event(type, { bubbles: true, composed: true }));
async function moved(read, ms = 500) {
  const before = read();
  await wait(ms);
  return Math.round(read() - before);
}
const pageY = () => scrollY;

async function part1() {
  beta = 40;
  check("off by default", !isOn() && (await moved(pageY)) === 0);
  beta = 60;
  tap(button());
  await wait(700);
  check("turns on", isOn() && asked === 1);
  check("still at neutral", (await moved(pageY)) === 0);
  beta = 57;
  check("still in dead zone", (await moved(pageY)) === 0);
  beta = 45;
  await wait(300);
  const slow = await moved(pageY);
  check("forward scrolls down", slow > 0, slow);
  beta = 38;
  await wait(300);
  const fast = await moved(pageY);
  check("more tilt is faster", fast > slow * 1.3, fast);

  touch("touchstart", document.querySelector("h1"));
  await wait(50); // Safari may still apply the frame that was in flight.
  check("pauses under a finger", (await moved(pageY)) === 0);
  touch("touchend", document.querySelector("h1"));
  await wait(200);
  check("resumes after touch", (await moved(pageY)) > 0);

  sensorOn = false;
  await wait(600);
  check("stops without data", (await moved(pageY)) === 0);
  sensorOn = true;
  beta = 75;
  await wait(400);
  check("backward scrolls up", (await moved(pageY)) < 0);

  button().click();
  await wait(50); // As above, one frame may be in flight.
  check("turns off", !isOn() && (await moved(pageY)) === 0);
  tap(button());
  await wait(500);
  check("off and on recalibrates", isOn() && (await moved(pageY)) === 0);

  const box = document.querySelector("#box");
  Object.assign(box.style, { height: "150px", overflowY: "auto" });
  scrollTo(0, 0);
  touch("touchstart", box.firstElementChild);
  touch("touchend", box.firstElementChild);
  beta = 60;
  await wait(500);
  const boxMoved = await moved(() => box.scrollTop);
  check("scrolls the touched container", boxMoved > 0 && scrollY === 0, boxMoved);
  box.scrollTop = box.scrollHeight;
  check("then moves on to the page", (await moved(pageY)) > 0);
  document.documentElement.style.overflow = "hidden";
  await wait(600);
  check("leaves a locked page alone", (await moved(pageY)) === 0);
  document.documentElement.style.overflow = "";
}

async function part2() {
  check("shows off when permission is gone", !isOn());
  tap(document.body, () => touch("touchend", document.body));
  check("page taps don't ask", asked === 0);
  tap(button());
  await wait(500);
  check("asks again and turns on", asked === 1 && isOn());
  check("turning on ignores the old neutral", (await moved(pageY)) === 0);
  localStorage.setItem("settings", JSON.stringify({ maxSpeed: 100 }));
}

async function part3() {
  await wait(300);
  check("carries on after a reload", isOn());
  // Part 2 calibrated at 85, so holding 105 must scroll up, at the saved maximum speed.
  const distance = await moved(pageY);
  check("keeps neutral and saved speed", distance < 0 && distance >= -65, distance);
}

async function part4() {
  tap(button());
  await wait(200);
  check("shows off when denied", asked === 1 && !isOn() && (await moved(pageY)) === 0);
}

addEventListener("load", async () => {
  await wait(300);
  try {
    if (part > 1) {
      beta = part === 2 ? 85 : 105;
      scrollTo(0, 1000);
      await wait(100);
    }
    await [part1, part2, part3, part4][part - 1]();
  } catch (error) {
    check("scenario ran", false, error.stack);
  }
  await fetch("/result", { method: "POST", body: `part ${part}\n${lines.join("\n")}\n` });
  if (part < 4) setTimeout(() => (location.search = `?part=${part + 1}`), part === 2 ? 3000 : 0);
  else fetch("/result", { method: "POST", body: "done" });
});
