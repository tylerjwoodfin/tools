import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

// Userscripts wraps the code in a function with destructured parameters, where a
// top-level "use strict" is a syntax error that stops the whole script silently.
test("the built script compiles the way Userscripts runs it", async () => {
  const file = new URL("../userscript/tilt-scroll.user.js", import.meta.url);
  const code = await readFile(file, "utf8");
  assert.doesNotThrow(() => Function("{GM,GM_info}", `${code} //# sourceURL=tilt-scroll`));
});
