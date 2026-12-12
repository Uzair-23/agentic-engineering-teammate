.PHONY: up down logs migrate seed \
	lint lint-api lint-worker lint-web format-api format-worker \
	typecheck typecheck-api typecheck-worker typecheck-web \
	test test-api test-worker build-web check

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

migrate:
	docker compose run --rm api alembic upgrade head

seed:
	docker compose run --rm api python -m scripts.seed_dev_data

lint-api:
	cd services/api && uv run ruff check .

format-api:
	cd services/api && uv run ruff format --check .

lint-worker:
	cd services/agent-worker && uv run ruff check .

format-worker:
	cd services/agent-worker && uv run ruff format --check .

lint-web:
	cd apps/web && npm run lint

lint: lint-api format-api lint-worker format-worker lint-web

typecheck-api:
	cd services/api && uv run mypy .

typecheck-worker:
	cd services/agent-worker && uv run mypy .

typecheck-web:
	cd apps/web && npm run typecheck

typecheck: typecheck-api typecheck-worker typecheck-web

test-api:
	cd services/api && uv run pytest -v

test-worker:
	cd services/agent-worker && uv run pytest -v

test: test-api test-worker

build-web:
	cd apps/web && npm run build

check: lint typecheck test build-web
