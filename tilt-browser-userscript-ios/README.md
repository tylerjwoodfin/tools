# Tilt Scroll for iPhone

Scroll web pages in Safari by tilting your iPhone. Tilt the top away from you to scroll down, and toward you to scroll up. The further you tilt, the faster it goes.

It's a userscript, so there's no app to build and no Apple Developer account to pay for. It's free, and it doesn't collect or send any data.

## What you need

- An iPhone with iOS 16.4 or later
- The free [Userscripts](https://apps.apple.com/app/userscripts/id1463298887) extension for Safari

## Install

1. Install Userscripts from the App Store and open it once.
2. Turn on Userscripts in Safari's extension settings, and allow it on all websites.
3. In Safari, open [tilt-scroll.user.js](https://raw.githubusercontent.com/tylerjwoodfin/tools/main/tilt-browser-userscript-ios/userscript/tilt-scroll.user.js). You'll see a page of code.
4. Open the Userscripts popup from Safari's page menu and tap the install prompt.
5. Reload any page that was already open. A faded ⇅ button appears at the bottom right.

To update, repeat steps 3 to 5. To remove it, delete or turn off "Tilt Scroll" in Userscripts.

## Use

1. Hold your phone the way you like to read.
2. Tap the ⇅ button. The first time on each site, iOS asks for motion access, so tap **Allow**.
3. When the button is blue, tilt to scroll. Tap it again to stop.

- **To recalibrate**, turn it off and on again. The position you're holding when you turn it on becomes the resting position.
- **Touch works as usual.** Tilt scrolling pauses while you touch the screen, and until a flick finishes.
- **It stays on across reloads and links** on the same site. Every other site stays off until you turn it on there.
- **Scrollable areas inside a page** work too. Touch one first to choose it.

## If something's wrong

| Problem | What to do |
|---|---|
| No ⇅ button | Check that Userscripts is allowed on the site and that Tilt Scroll is turned on in its popup, then reload the page. |
| The button stays grey when tapped | You may have tapped "Don't Allow". Quit and reopen Safari, then try again. Motion access also needs an HTTPS page. |
| The button is grey after reopening Safari | This is normal. iOS forgets motion access when Safari quits, so tap the button and allow it again. |
| It scrolls while you hold still | Turn it off and on again to recalibrate. |

## Limits

- iOS asks for motion access once per site each time Safari starts. A script can't make it permanent.
- The screen can still auto-lock while you read, because tilting doesn't count as touching it.
- It doesn't scroll content inside iframes, and it doesn't run where Safari extensions can't, such as the start page.
- It can't read the tilt when you lie on your side with the page still in portrait.
- Landscape is supported, but so far only checked by automated tests.

## Privacy

The script reads the motion sensor only while the button is blue and the page is visible. The readings are used on the page to work out the scroll speed. It makes no network requests. Userscripts stores which sites are on and your last resting position, on your phone.

## Change the feel

The dead zone (5°), sensitivity and maximum speed are the `DEFAULTS` in [src/settings.ts](src/settings.ts). Change them, run `npm run build`, and install the new script on your phone. To install from a computer on the same Wi-Fi, run:

```bash
python3 -m http.server 8000 --directory userscript
```

Then open `http://<computer-name-or-IP>:8000/tilt-scroll.user.js` in Safari on the phone.

## Develop

Needs a version of Node.js that runs TypeScript directly (22.18 or later).

```bash
npm install
npm run check      # types
npm run build      # writes userscript/tilt-scroll.user.js
npm test           # tilt math, and whether the build loads in Userscripts
npm run simulator  # then open http://localhost:8123/ in the iOS Simulator
```

| File | What it does |
|---|---|
| `src/main.ts` | Permission, on/off state and page visibility |
| `src/tilt.ts` | Turns sensor angles into scroll speed |
| `src/motion.ts` | Reads the sensor, smooths it and drives each frame |
| `src/scroller.ts` | Picks what to scroll and gives way to touch |
| `src/button.ts` | The ⇅ button |
| `src/settings.ts` | Defaults and saved state |

The simulator page tests scrolling in real Safari and prints the results in the terminal. The simulator has no motion sensor, so the page fakes the sensor, the permission prompt and saved state. Check those on a real iPhone.

## License

[MIT](../LICENSE.md)
