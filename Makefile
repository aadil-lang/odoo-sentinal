.PHONY: up down logs seed test test-integration lint run-once mcp-server demo

DOCKER_COMPOSE ?= docker compose
UV ?= uv

up:
	$(DOCKER_COMPOSE) up -d --build

down:
	$(DOCKER_COMPOSE) down

logs:
	$(DOCKER_COMPOSE) logs -f

seed:
	$(UV) run python scripts/seed_odoo.py

test:
	$(UV) run pytest -m "not integration"

test-integration:
	$(UV) run pytest -m integration

lint:
	$(UV) run ruff check sentinel mcp_odoo scripts tests

run-once:
	$(UV) run python -m sentinel.cli run-once

mcp-server:
	$(UV) run python -m mcp_odoo.server

demo:
	$(UV) run python scripts/demo_e2e.py
