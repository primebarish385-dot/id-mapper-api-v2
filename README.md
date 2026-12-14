# ID Mapper API

FastAPI service for mapping TMDB IDs to IMDb IDs and AniList IDs to MAL IDs, with optional Upstash Redis caching and dynamic numbered API keys.

## Local setup

1. Use Python 3.13 (the version is pinned in `.python-version`).
2. Create a virtual environment.
3. Install dependencies: `pip install -r requirements.txt`.
4. Copy `.env.example` to `.env` and add your API keys.
5. Start the API: `uvicorn main:app --host 0.0.0.0 --port 10000`.

## Render deployment

This repository includes `render.yaml` for a Render Blueprint deployment. Connect the repository to Render and create the Blueprint. During the initial setup, provide `TMDB_KEY_1` and `FLOWDA_KEY_1` when prompted.

After deployment, add optional Upstash credentials in the Render service's Environment settings:

- `UPSTASH_REDIS_REST_URL`
- `UPSTASH_REDIS_REST_TOKEN`

To add more API keys, add numbered variables such as `TMDB_KEY_2`, `TMDB_KEY_3`, `FLOWDA_KEY_2`, and so on. The application discovers numbered keys automatically. Do not commit `.env` or real credentials.

Render uses the `/health` endpoint for health checks. API documentation is available at `/docs` after deployment.
