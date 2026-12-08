# Orrry

AI bug-investigation and verification engine (`ai-engine/`).

## Prerequisites

Python 3.12, `uv`, Docker & Docker Compose, Git.

## Setup & Start

```bash
cd ai-engine
uv sync --locked
cp -n .env.example .env   # then paste your GEMINI_API_KEY in .env
docker compose up -d --wait
uv run orrry migrate
```

## Run Commands

```bash
uv run orrry validate --request path/to/request.json
uv run orrry run --request path/to/request.json
uv run orrry status --run-id <run_id>
uv run orrry resume --run-id <run_id>
uv run orrry abandon --run-id <run_id>
uv run orrry prune-artifacts --older-than-days 30
```

## Tests & Lint

```bash
cd ai-engine
uv run ruff check src tests benchmarks
uv run ruff format --check src tests benchmarks
uv run pytest tests/unit -v
uv run pytest tests/integration -v
```

## Stop Local DB

```bash
cd ai-engine
docker compose down
```
