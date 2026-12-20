VENV ?= venv
BIN := $(if $(wildcard $(VENV)/bin/python),$(VENV)/bin/,)
PYTHON := $(BIN)python

SRC := src api
TESTS := tests

DB_CONTAINER ?= trendbyte-pg
DB_PORT ?= 55432
LOCAL_DB_URL ?= postgresql://trendbyte:trendbyte@localhost:$(DB_PORT)/trendbyte

install:
	$(PYTHON) -m pip install -e ".[dev]"
	$(PYTHON) -m pip install -r requirements.txt

lint:
	$(BIN)ruff format --check $(SRC) $(TESTS)
	$(BIN)ruff check $(SRC) $(TESTS)

format:
	$(BIN)ruff format $(SRC) $(TESTS)
	$(BIN)ruff check --fix $(SRC) $(TESTS)

typecheck:
	$(BIN)mypy

test-unit:
	env -u TEST_DATABASE_URL GITHUB_TOKEN=dummy $(PYTHON) -m pytest $(TESTS) --cov=src --cov=api --cov-report=term-missing

test-integration: db-up
	TEST_DATABASE_URL=$(LOCAL_DB_URL) DATABASE_URL=$(LOCAL_DB_URL) GITHUB_TOKEN=dummy \
		$(PYTHON) -m pytest $(TESTS) -v --tb=short

test: db-up
	TEST_DATABASE_URL=$(LOCAL_DB_URL) DATABASE_URL=$(LOCAL_DB_URL) GITHUB_TOKEN=dummy \
		$(PYTHON) -m pytest $(TESTS) --cov=src --cov=api --cov-report=term-missing --cov-fail-under=70

audit:
	$(BIN)pip-audit -r requirements.txt --strict

db-up:
	@docker start $(DB_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(DB_CONTAINER) \
		-e POSTGRES_USER=trendbyte -e POSTGRES_PASSWORD=trendbyte -e POSTGRES_DB=trendbyte \
		-p $(DB_PORT):5432 postgres:16 >/dev/null
	@until docker exec $(DB_CONTAINER) pg_isready -U trendbyte >/dev/null 2>&1; do sleep 1; done
	@echo "postgres ready on localhost:$(DB_PORT)"

db-down:
	docker stop $(DB_CONTAINER)

migrate-local: db-up
	DATABASE_URL=$(LOCAL_DB_URL) GITHUB_TOKEN=dummy $(PYTHON) -m src.infra.migrate

check: lint typecheck test audit

.PHONY: install lint format typecheck test-unit test-integration test audit db-up db-down migrate-local check
