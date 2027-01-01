# Steps

Saves daily step totals from Apple Health to MongoDB for the habit tracker: database `steps`, collection `days`, one `{_id: "YYYY-MM-DD", steps, updated_at}` document per day. This repo is public, so the numbers stay in MongoDB.

The **Daily Steps** shortcut sends the last two weeks of daily totals to cloud over SSH, so a missed day fills itself in on the next run. Only full days are saved.

## Set up

1. On the Mac, build and sign the shortcut, then open it to import it. It syncs to the phone.

   ```bash
   python3 ~/git/tools/steps/shortcut.py
   open "$HOME/git/tools/steps/Daily Steps.shortcut"
   ```

2. On the phone, run it once and allow it to read Steps and use SSH. The notification says how many days it saved.
3. In Shortcuts, Automation, add one for 12:05pm every day that runs **Daily Steps** immediately.

## Tests

```bash
cd ~/git/tools/steps && python3 -m unittest
```
