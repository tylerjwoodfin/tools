import assert from "node:assert/strict";
import { test } from "node:test";
import { angleBetween, screenPitch, scrollSpeed } from "../src/tilt.ts";

const settings = { deadZone: 5, sensitivity: 8, maxSpeed: 1200 };
const near = (actual: number | null, expected: number) =>
  assert.ok(actual !== null && Math.abs(actual - expected) < 0.01, `${actual} ≠ ${expected}`);

test("portrait pitch follows beta, including past vertical", () => {
  for (const beta of [0, 45, 90, 120]) near(screenPitch(beta, 0, 0), beta);
  near(screenPitch(-45, 0, 180), 45);
});

test("landscape pitch works both ways round", () => {
  near(screenPitch(0, -45, 90), 45);
  near(screenPitch(0, 45, -90), 45);
  near(screenPitch(0, 45, 270), 45);
});

test("landscape pitch is continuous where gamma flips at vertical", () => {
  near(screenPitch(0, -89, 90), 89);
  // One more step past vertical is reported as beta 180, gamma 89.
  near(screenPitch(180, 89, 90), 91);
});

test("no pitch while the phone is on its side", () => {
  assert.equal(screenPitch(0, 80, 0), null);
  assert.equal(screenPitch(80, 0, 90), null);
});

test("angle difference wraps", () => {
  assert.equal(angleBetween(170, -170), 20);
  assert.equal(angleBetween(-170, 170), -20);
});

test("forward scrolls down, backward scrolls up, dead zone does nothing", () => {
  assert.ok(scrollSpeed(40, 60, settings) > 0);
  assert.ok(scrollSpeed(80, 60, settings) < 0);
  assert.equal(scrollSpeed(55, 60, settings), 0);
  assert.equal(scrollSpeed(65, 60, settings), 0);
});

test("speed starts gently, rises with tilt and stops at the maximum", () => {
  assert.ok(scrollSpeed(54.9, 60, settings) < 1);
  assert.ok(scrollSpeed(45, 60, settings) > scrollSpeed(50, 60, settings));
  assert.equal(scrollSpeed(-20, 60, settings), 1200);
});
