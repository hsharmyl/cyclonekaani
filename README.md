# Cyclone Kaani tracker

Static page plus an hourly GitHub Actions job. No server, no keys.

- `index.html`: the tracker. It loads `data/data.json`; if that is missing it uses the bulletin built into the page.
- `scripts/fetch.py`: runs hourly. It pulls the latest IMD National Bulletin PDF (track, issue time, Maldives wind/sea text), Open-Meteo daily wind and gusts per atoll and an hourly wind grid for the map, and METAR from Maldivian airports. If a source fails, the last good data stays and the error is written to `data.json` under `errors`.
- `data/history.json`: every observed centre from past bulletins, so the past track stays drawn.

## Setup (about 5 minutes)

1. Create a public repo on GitHub and push these files to `main`.
2. Settings > Pages > Source: Deploy from a branch, `main`, `/ (root)`.
3. Settings > Actions > General > Workflow permissions: Read and write.
4. Actions > Update cyclone data > Run workflow, then check the run log for `errors: none`.

The site goes live at `https://hsharmyl.github.io/cyclonekaani/`.

## Notes

- Scheduled runs can start 10 to 30 minutes late when GitHub is busy. GitHub pauses schedules after 60 days with no commits; the hourly data commits keep it active while there is data to change.
- If the IMD step fails on every run, IMD may be blocking GitHub's servers. The rest still updates.
- For a new storm, nothing changes: the script reads whatever bulletin the IMD cyclone page links. Raise `END_DATE` in `scripts/fetch.py` to extend the model data.
- The page title says Cyclone Kaani; edit the `<h1>` in `index.html` for the next storm.
