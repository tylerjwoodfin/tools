# Tools
- This repository serves as a centralized location for various tools and scripts that have been customized to streamline my personal workflow.
- This is all organized into folders, each representing a specific aspect of my workflow and containing relevant tools and scripts.
- Feel free to use this code as you see fit (within the bounds of the license), but don't expect it to work on your machine.

## Recommended: Cabinet
- If you intend to run any of this in any meaningful way, you'll need [cabinet](https://pypi.org/project/cabinet/), my utility for storing and managing variables across projects.

## OpenClaw
- [`openclaw/`](openclaw/) — personal OpenClaw skills: diary, food, words, and media requests (`media_cli.py`).

## Life-ops MCP
- [`lifeops-mcp/`](lifeops-mcp/) — stdio MCP server exposing Cabinet, RemindMail, foodlog, milestone, and Immich search to Cursor.

## Vikunja / GitHub agent helpers
- [`vikunja/ticket.py`](vikunja/ticket.py) — fetch/list/finish TJW tickets (`get`, `ls`, `finish`) via `http://127.0.0.1:3456/api/v1`.
- [`github/ensure_gh_auth.py`](github/ensure_gh_auth.py) — sync Cabinet `backloggist.github_token` into `gh` auth.

## Vocab
- [`vocab/`](vocab/) — `vocab <word>` adds a word, `vocab --list` shows the list, and `vocab -rm <word>` removes one. The list is `~/syncthing/network/vocab.json`.

## Early bedtime
- [`bedtime/`](bedtime/) — at noon, if Apple Health sleep last night was under 7 hours and today is not a holiday, send an Early Bedtime reminder and block Pi-hole at 8:30pm.

## Amazon order (Playwright)
- [`amazon/`](amazon/) — `amazon <description>` searches Amazon, uses ChatGPT to pick a match, confirms, and places the order. Optional browser server: `~/git/docker/playwright`.

## Tilt Scroll for iPhone
- [`tilt-browser-userscript-ios/`](tilt-browser-userscript-ios/) — scroll web pages in Safari by tilting your iPhone. A free userscript that doesn't need Cabinet or a computer.

## See Other READMEs
- Most folders contain a README that you should check out for more specific information. Happy coding!