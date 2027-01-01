# Early bedtime

If Apple Health shows less than 7 hours asleep from 6pm yesterday through noon:

- RemindMail sends **Early Bedtime** at noon.
- Pi-hole runs `downtime.py block afternoon --force` (the same YouTube/Roblox list as the regular cron) an hour early: 8:30pm instead of 9:30pm, or 10:30pm instead of 11:30pm when tomorrow is a Saturday, Sunday, or holiday.
- Cherry sends a Telegram reminder at 8:30pm to be in bed by 10pm, or by 11pm when tomorrow is a Saturday, Sunday, or in `cabinet -g holidays`.
- Do Not Disturb turns on at 8:30pm when the shortcut below runs.
- `one-hour-of-distraction` refuses to run from the early block time until 4am.

A night with no sleep samples does not arm the protocol. The 9:30pm cron still runs on its usual days.

## Cloud crontab

On cloud, after this repo is on `main`:

```cron
30 20 * * * if [ -f "$HOME/git/tools/bedtime/early_bedtime.py" ]; then /usr/bin/python3 "$HOME/git/tools/bedtime/early_bedtime.py" apply; fi
30 22 * * * if [ -f "$HOME/git/tools/bedtime/early_bedtime.py" ]; then /usr/bin/python3 "$HOME/git/tools/bedtime/early_bedtime.py" apply; fi
```

The `if` keeps the job quiet until the file is present.

## Shortcuts

`shortcuts.py` writes two shortcut files. The Shortcuts app rejects the unsigned plists, so run the script on the Mac: it signs them with `shortcuts sign --mode people-who-know-me` (local, your devices only) and then you can import both so they sync to the phone:

- **Early Bedtime Check** — personal automation, every day at 12:00pm, run immediately. Allow Shortcuts to read Sleep in Health.
- **Early Bedtime Do Not Disturb** — personal automation, every day at 8:30pm, run immediately.

The check shortcut SSHes to cloud (`192.168.1.101` port `62561`), the same host as Daily food log. It has three actions and no loop: find sleep since yesterday, send it as `VALUES`, `STARTS`, and `ENDS` lists, and show the reply (for example `Slept 6h 12m. Early bedtime tonight.`). Cloud adds up Core, Deep, and REM and saves the total in `cabinet -g bedtime sleep_hours`.

After the Do Not Disturb shortcut is in the local Shortcuts library, the Mac can run it at 8:30pm. Focus has to be shared across devices for that to change the phone.

```bash
ln -sf ~/git/tools/bedtime/launchd/com.tyler.early-bedtime-dnd.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.tyler.early-bedtime-dnd.plist
```

```bash
python3 ~/git/tools/bedtime/shortcuts.py
```

## Sleep history

`check` also saves the night to MongoDB for the habit tracker: database `sleep`, collection `nights`, on the same server as Cabinet. Each document is `{_id: "YYYY-MM-DD", hours, source, updated_at}`, where the date is the morning the night ended. A night with no samples has no document.

To fill in past nights, open Health on the iPhone, tap the profile picture, then Export All Health Data. Copy the zip to cloud, outside this repo:

```bash
python3 ~/git/tools/bedtime/import_health.py ~/export.zip --dry-run
python3 ~/git/tools/bedtime/import_health.py ~/export.zip
rm ~/export.zip
```

It is safe to run again: a night that is already saved is replaced. This repo is public, so health data stays in MongoDB. `.gitignore` covers the export's file names as a backstop.

## Manual check

```bash
python3 ~/git/tools/bedtime/early_bedtime.py check --hours 6.2 --dry-run
python3 ~/git/tools/bedtime/early_bedtime.py status
python3 ~/git/tools/bedtime/early_bedtime.py apply --dry-run
```

`status` prints `early` or `normal` and nothing else.

## Tests

```bash
cd ~/git/tools/bedtime && python3 -m unittest
```
