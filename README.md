# Weather feed

A small, automatic weather file for an in-world tablet in a VRChat world.

Every hour, a GitHub Actions job runs these steps:
1. It reads the cities in `cities.json`.
2. It fetches their forecasts from Open-Meteo in small batches of 8 cities. No API key is needed.
3. It checks the result.
4. It publishes `v3/weather.json` on this repository's GitHub Pages site.

If anything is wrong, nothing is published and the previous file stays online.

- **Feed URL:** `https://<user>.github.io/<repo>/v3/weather.json`. The path is versioned because the URL is built into the world: a future schema change gets a new `/v4/` path, and the old path keeps working until no world uses it.
- **The old `/weather.json` (v2)** is no longer published. No uploaded world uses it.
- **Cities:** edit `cities.json` and commit. The feed rebuilds in about a minute.
- **Schema:** see the top of `build_weather.py` (schema v3, plain ASCII). Regions may have sub-groups; at most 12 cities per tablet screen.
- **Privacy:** the feed holds only public weather for a fixed list of cities. No visitor data is collected or stored here.
- **`data` branch:** holds one commit with the latest published file. The job replaces it each run, which keeps the scheduled job active (GitHub pauses inactive schedules after 60 days). Please don't commit to it.

## Data licence and attribution
Weather data by [Open-Meteo.com](https://open-meteo.com/), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

Changes made to the data: values are rounded to whole numbers and reduced to a short summary per city:
- current conditions;
- the next 6 hours;
- 3 days.

Open-Meteo's free API is for non-commercial use: https://open-meteo.com/en/terms.

The code in this repository (`build_weather.py` and the workflow) may be reused freely.
