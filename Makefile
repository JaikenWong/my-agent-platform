.PHONY: help up down test lint fmt schema-check build images smoke

CONTROL_PLANE := control-plane
MIDDLEWARES := extensions/platform-middlewares

help:
	@echo "Targets:"
	@grep -E '^[a-zA-Z_-]+:' $(MAKEFILE_LIST) | cut -d: -f1 | sort | sed 's/^/  /'

up:
	docker compose up -d --build
	@echo "control plane: http://localhost:8080/readyz"

down:
	docker compose down

test:
	cd $(CONTROL_PLANE) && python -m pytest

lint:
	cd $(CONTROL_PLANE) && ruff check .
	cd $(MIDDLEWARES) && ruff check .

fmt:
	cd $(CONTROL_PLANE) && ruff format .
	cd $(MIDDLEWARES) && ruff format .

schema-check:
	cd $(CONTROL_PLANE) && python -m pytest tests/test_schema_contract.py -v

build:
	cd $(CONTROL_PLANE) && python -m build

images:
	docker build -t ghcr.io/jaikenwong/my-agent-platform-control-plane:latest $(CONTROL_PLANE)

smoke:
	./scripts/smoke.sh
