import { readFileSync } from "node:fs";
import { build } from "esbuild";

const { version } = JSON.parse(readFileSync("package.json", "utf8"));

await build({
  entryPoints: ["src/main.ts"],
  outfile: "userscript/tilt-scroll.user.js",
  bundle: true,
  format: "iife",
  target: "safari16.4",
  charset: "utf8",
  // Leaves out a top-level "use strict", which Userscripts cannot run (see test/bundle.test.ts).
  tsconfigRaw: {},
  banner: {
    js: `// ==UserScript==
// @name         Tilt Scroll
// @description  Scroll by tilting your iPhone. Off until you turn it on for a site.
// @version      ${version}
// @match        *://*/*
// @inject-into  content
// @run-at       document-end
// @noframes
// @grant        GM.getValue
// @grant        GM.setValue
// ==/UserScript==
// Generated from src/ by "npm run build". Do not edit.`,
  },
});
