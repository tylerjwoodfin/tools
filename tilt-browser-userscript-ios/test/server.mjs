// Runs the built userscript through test/scenario.js on a strict-CSP page.
// Open http://localhost:8123/ in the iOS Simulator; results print here.
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";

const files = {
  "/scenario.js": new URL("scenario.js", import.meta.url),
  "/tilt-scroll.js": new URL("../userscript/tilt-scroll.user.js", import.meta.url),
};
const csp =
  "default-src 'none'; script-src 'self'; connect-src 'self'; require-trusted-types-for 'script'";
const filler = "<p>Filler paragraph.</p>".repeat(100);
const page = `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Tilt Scroll test</title>
<script src="/scenario.js"></script><h1>Strict CSP page</h1><a href="#x" id="link">Link</a>
<div id="box">${filler}</div>${filler}<script src="/tilt-scroll.js"></script></html>`;

createServer(async (request, response) => {
  const { pathname } = new URL(request.url, "http://localhost");
  if (pathname === "/result") {
    let body = "";
    for await (const chunk of request) body += chunk;
    console.log(body);
    response.end();
  } else if (files[pathname]) {
    response.setHeader("content-type", "text/javascript; charset=utf-8");
    const code = await readFile(files[pathname], "utf8");
    // Same wrapper as the Userscripts app, minus eval, which this page's CSP blocks.
    response.end(
      pathname === "/tilt-scroll.js" ? `(function ({GM, GM_info}) {${code}\n})({GM: window.GM});` : code,
    );
  } else {
    response.setHeader("content-type", "text/html; charset=utf-8");
    response.setHeader("content-security-policy", csp);
    response.end(page);
  }
}).listen(8123, "127.0.0.1", () => console.log("http://localhost:8123/"));
