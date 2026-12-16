# T-Recs (Boundless Boston Navigator)

A Boston night planner for students. It finds places that are **open when you want to go, fit your budget, and that you can get to and back from**, on foot or by the T before the last train home.

Built by a team at Boston Hacks 2026. This fork highlights **my part: the backend and API integrations** that bring in the live data.

**Live demo:** https://boundless-boston-web-5ze8.onrender.com · **API:** https://boundless-boston-api-5ze8.onrender.com

## What I built

**Data integrations**
- **MBTA (the T):** round trips by subway, including one transfer between lines, the last train home, and service alerts. Nearest stops are found locally, so no user location is sent to the MBTA.
- **Google Places:** venues, ratings, hours and prices, with an **OpenStreetMap backup** when Google is unavailable.
- **Gemini:** turns free-text requests ("cheap ramen near Harvard tonight") into a structured search, and writes a short "Why this place?" line. Both fall back to simple rules if Gemini is down.
- **OpenRouteService:** real street-routed walking times.
- **National Weather Service:** the forecast, which feeds into the ranking.
- **Red Sox and Bruins schedules:** home games near a place count toward its score.

**Last-train reliability (Tiger Data)**
- A recorder logs MBTA predictions against the schedule into a time-series database, so each card can say "the last train ran 3 min late on average over the last 12 hours."

**Ranking**
- A scoring model that weighs whether a place is open, fits the budget, can be reached by transit, and what the weather and events are like. The weights live in one config file (`scoring/weights.yaml`).

**Reliability and deployment**
- Rate limits on endpoints that spend API quota, a source-health view showing which feeds are live, and every number labeled as live, cached, demo or unavailable.
- Deployed on Render, with CI (tests, plus a Playwright browser walkthrough) that deploys automatically after merges to `main`.

## Tech

Python · FastAPI · PostgreSQL (Tiger Data) · React + Vite · Render · GitHub Actions

## Run locally

Requires Python 3.12 and Node.js 20+. Demo mode uses labeled sample data and needs no API keys.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r backend/requirements.txt
APP_MODE=demo uvicorn app.main:app --app-dir backend --reload --port 8000
```

In another terminal: `pnpm install && pnpm dev`, then open http://localhost:5173. API docs are at http://localhost:8000/docs.

For live data, copy `.env.example` to `.env`, set `APP_MODE=live`, and add your keys.

## More detail

- [docs/DESIGN.md](docs/DESIGN.md): design choices and how ranking works
- [docs/SOURCES.md](docs/SOURCES.md): data sources
- [docs/architecture/](docs/architecture/): system architecture
