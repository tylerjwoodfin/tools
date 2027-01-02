# dailystatus
- Feel free to clone, but this is very custom to my setup and backup process
- Backs up logs, crontab, etc.
- Sends me an email each day with my home automation status, the weather forecast, Spotify information, and anything else I find useful

## Email layout

1. Greeting + casual tomorrow weather (`<b>Weather</b> is 68° and partly cloudy tomorrow`) from Cabinet `weather.data`
2. **Personal Metrics** table
3. Other sections (foodlog, Spotify details, warnings table, …)

## Personal Metrics

Fields (missing data → `unknown / not configured`, never crash the email):

| Check | Source |
|-------|--------|
| Borg backups | `borg list` on `keys.borg.repo` (+ recent `~/.cabinet/log/borg-errors`); on hosts without that repo, `quality.cloud.borg_last_archive` from cloud's `quality/service_check.py` |
| Disk free space | Cabinet `quality.<host>.free_gb` from `quality/service_check.py` |
| Pi-hole | Local Docker `pihole` container + `pihole status` when available; waits up to 60s because Docker starts slowly on rainbow |
| Rainbow | Ping host from `path.rainbow-borg`; `quality.rainbow.updated_at` as “last health check”; uptime when running on rainbow |
| Spotify analytics | `Checked <age>; <n> songs; avg year <full decimal>.` from `spotipy` |
| Errors / warnings (24h) | Prefer Cabinet **Loki**; when issues exist, `(source: loki)` links to Grafana Explore |

The detailed errors/warnings section below the scorecard uses the same query, rendered as a compact level/message table with errors first.

## dependencies
- requests (`pip install requests`)
- [cabinet](https://pypi.org/project/cabinet/)
- Data comes from logs or information in `cabinet` produced by `../weather.py`

## usage

```bash
python3 main.py           # send email
python3 main.py --dry-run # print plain-text preview
```
