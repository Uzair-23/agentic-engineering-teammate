.PHONY: up down logs migrate seed smee eval eval-plan eval-code eval-verify eval-e2e \
	eval-lite eval-smoke eval-full eval-label eval-report \
	lint lint-api lint-worker lint-eval lint-github-client lint-repo-tools lint-sandbox-worker lint-shared-schemas lint-web \
	format-api format-worker format-eval format-github-client format-repo-tools format-sandbox-worker format-shared-schemas \
	typecheck typecheck-api typecheck-worker typecheck-eval typecheck-github-client typecheck-repo-tools typecheck-sandbox-worker typecheck-shared-schemas typecheck-web \
	test test-api test-worker test-eval test-github-client test-repo-tools test-sandbox-worker test-sandbox-docker test-shared-schemas test-web build-web check sandbox-images sandbox-selftest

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

smee:
	$(info npx --yes smee-client --url "$(or $(SMEE_URL),https://smee.io/<channel-id>)" --target http://127.0.0.1:8000/api/v1/webhooks/github)
	@:

lint-api:
	cd services/api && uv run ruff check .

format-api:
	cd services/api && uv run ruff format --check .

lint-worker:
	cd services/agent-worker && uv run ruff check .

format-worker:
	cd services/agent-worker && uv run ruff format --check .

lint-eval:
	cd services/agent-worker && uv run ruff check ../../evaluation

format-eval:
	cd services/agent-worker && uv run ruff format --check ../../evaluation

lint-github-client:
	cd packages/github-client && uv run ruff check .

format-github-client:
	cd packages/github-client && uv run ruff format --check .

lint-repo-tools:
	cd packages/repo-tools && uv run ruff check .

format-repo-tools:
	cd packages/repo-tools && uv run ruff format --check .

lint-sandbox-worker:
	cd services/sandbox-worker && uv run ruff check .

format-sandbox-worker:
	cd services/sandbox-worker && uv run ruff format --check .

lint-shared-schemas:
	cd packages/shared-schemas && uv run ruff check .

format-shared-schemas:
	cd packages/shared-schemas && uv run ruff format --check .

lint-web:
	cd apps/web && npm run lint

lint: lint-api format-api lint-worker format-worker lint-eval format-eval lint-github-client format-github-client lint-repo-tools format-repo-tools lint-sandbox-worker format-sandbox-worker lint-shared-schemas format-shared-schemas lint-web

typecheck-api:
	cd services/api && uv run mypy .

typecheck-worker:
	cd services/agent-worker && uv run mypy .

typecheck-eval:
	cd services/agent-worker && uv run mypy ../../evaluation

typecheck-github-client:
	cd packages/github-client && uv run mypy .

typecheck-repo-tools:
	cd packages/repo-tools && uv run mypy .

typecheck-sandbox-worker:
	cd services/sandbox-worker && uv run mypy .

typecheck-shared-schemas:
	cd packages/shared-schemas && uv run mypy .

typecheck-web:
	cd apps/web && npm run typecheck

typecheck: typecheck-api typecheck-worker typecheck-eval typecheck-github-client typecheck-repo-tools typecheck-sandbox-worker typecheck-shared-schemas typecheck-web

test-api:
	cd services/api && uv run pytest -v

test-worker:
	cd services/agent-worker && uv run pytest -v

test-eval:
	cd services/agent-worker && uv run pytest -v ../../evaluation/investigation/tests ../../evaluation/dataset/tests ../../evaluation/tools/tests ../../evaluation/tests

test-github-client:
	cd packages/github-client && uv run pytest -v

test-repo-tools:
	cd packages/repo-tools && uv run pytest -v

test-sandbox-worker:
	cd services/sandbox-worker && uv run pytest -v -m "not docker"

test-sandbox-docker: sandbox-images
	cd services/sandbox-worker && uv run pytest -v -m docker

test-shared-schemas:
	cd packages/shared-schemas && uv run pytest -v

test-web:
	cd apps/web && npm test

test: test-api test-worker test-eval test-github-client test-repo-tools test-sandbox-worker test-shared-schemas test-web

eval:
	cd services/agent-worker && uv run python ../../evaluation/investigation/run_eval.py $(EVAL_ARGS)

eval-plan:
	cd services/agent-worker && uv run python ../../evaluation/investigation/run_eval.py --stage plan $(EVAL_ARGS)

eval-code:
	cd services/agent-worker && uv run python ../../evaluation/investigation/run_eval.py --stage code $(EVAL_ARGS)

eval-verify:
	cd services/agent-worker && uv run python ../../evaluation/investigation/run_eval.py --stage verify $(EVAL_ARGS)

eval-e2e:
	cd services/agent-worker && uv run python ../../evaluation/investigation/run_eval.py --stage e2e $(EVAL_ARGS)

eval-lite:
	cd services/agent-worker && uv run python -m evaluation.run --suite lite $(EVAL_ARGS)

eval-smoke:
	cd services/agent-worker && uv run python -m evaluation.run --suite smoke $(EVAL_ARGS)

eval-full:
	cd services/agent-worker && uv run python -m evaluation.run --suite full $(EVAL_ARGS)

eval-label:
	cd services/agent-worker && uv run python -m evaluation.label $(EVAL_ARGS)

eval-report:
	cd services/agent-worker && uv run python -m evaluation.report $(EVAL_ARGS)

build-web:
	cd apps/web && npm run build

sandbox-images:
	docker build -t agentic-sandbox-python:local -f infra/docker/sandbox-python.Dockerfile .
	docker build -t agentic-sandbox-checkout:local -f infra/docker/sandbox-checkout.Dockerfile .

sandbox-selftest: sandbox-images
	docker compose build sandbox-manager
	docker compose run --rm sandbox-manager python -m runner.selftest

check: lint typecheck test build-web
