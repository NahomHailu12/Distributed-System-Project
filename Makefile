PROFILE ?= core
COMPOSE_DIR := infra/compose
COMPOSE_FILE := $(COMPOSE_DIR)/docker-compose.yml
PYTHON := $(shell command -v python3 2>/dev/null || echo python)

.PHONY: up down test lint prepare-core

prepare-core:
	$(PYTHON) scripts/prepare_core.py

up: prepare-core
	@if [ -f "$(COMPOSE_FILE)" ]; then \
		docker compose -f "$(COMPOSE_FILE)" --profile "$(PROFILE)" up -d --wait; \
	else \
		echo "Compose baseline not yet added (T03)."; \
	fi

down:
	@if [ -f "$(COMPOSE_FILE)" ]; then \
		docker compose -f "$(COMPOSE_FILE)" --profile "*" down --remove-orphans; \
	else \
		echo "Compose baseline not yet added (T03)."; \
	fi

lint:
	$(PYTHON) scripts/check_image_pins.py

test: lint
	@if command -v pytest >/dev/null 2>&1; then \
		pytest -q; \
	else \
		echo "pytest not installed yet; static checks passed."; \
	fi
