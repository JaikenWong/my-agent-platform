.PHONY: help up down test lint fmt schema-check build images smoke k8s-istio k8s-build k8s-up k8s-verify k8s-image-test

CONTROL_PLANE := control-plane
MIDDLEWARES := extensions/platform-middlewares

help:
	@echo "Targets:"
	@grep -E '^[a-zA-Z0-9_-]+:' $(MAKEFILE_LIST) | cut -d: -f1 | sort | sed 's/^/  /'

up:
	docker compose up -d --build
	@echo "control plane: http://localhost:8080/readyz"

.PHONY: langfuse-up langfuse-down
langfuse-up:
	docker compose -f docker-compose.yml -f docker-compose.langfuse.yml --profile langfuse up -d
	@echo "Langfuse UI: http://localhost:3000"

langfuse-down:
	docker compose -f docker-compose.yml -f docker-compose.langfuse.yml --profile langfuse stop langfuse-web langfuse-worker langfuse-postgres langfuse-redis langfuse-clickhouse langfuse-minio

down:
	docker compose -f docker-compose.yml -f docker-compose.langfuse.yml --profile langfuse down

test:
	cd $(CONTROL_PLANE) && python -m pytest

.PHONY: harness-test
harness-test:
	python3 scripts/harness-lab/run.py

.PHONY: sandbox-test
sandbox-test:
	python3 -m unittest discover -s scripts/harness-lab
	python3 scripts/harness-lab/matrix.py

# Rebuild the snapshot the console ships. The report is committed, so the
# console image carries a fixed result; re-run this only when the harnesses
# or the cases change, then rebuild the console image.
.PHONY: lab-export
lab-export:
	python3 scripts/harness-lab/matrix.py --export console/lab-results.json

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

# --- Kubernetes + Istio ---------------------------------------------------
# The Istio control plane, then the images, then the manifests, then the
# mesh verification.
k8s-istio:
	./scripts/k8s-istio.sh

k8s-build:
	./scripts/k8s-build.sh

k8s-up:
	./scripts/k8s-up.sh

.PHONY: k8s-image-test
k8s-image-test:
	cd scripts && python3 -m unittest test_k8s_images.py test_k8s_loki.py test_k8s_secrets.py test_k8s_langfuse.py test_k8s_secrets_langfuse.py -q

k8s-verify:
	./scripts/k8s-verify.sh

# Minimal post-deploy acceptance for confirm/budget/alerts/skill/authz.
# Without kubectl: exits 0 with SKIP. With PLATFORM_ACCEPTANCE_CP_URL + tokens:
# exercises /metrics and a soft alerts probe; Path B / Skill / Authz remain manual.
.PHONY: cluster-acceptance
cluster-acceptance:
	./scripts/cluster-acceptance.sh

# Configure the Feishu single sign on from the environment and check that
# Feishu accepts the redirect URL.
feishu-verify:
	./scripts/k8s-feishu-verify.sh

# Feishu confirmation path B against a real upstream DeerFlow Gateway (opt-in;
# needs a checkout whose backend/.venv has been synced with `uv sync`).
.PHONY: gateway-confirm-e2e
gateway-confirm-e2e:
	@test -n "$(DEERFLOW_SRC)" || (echo "usage: make gateway-confirm-e2e DEERFLOW_SRC=/path/to/deer-flow" && exit 2)
	cd $(CONTROL_PLANE) && DEERFLOW_SRC=$(DEERFLOW_SRC) ./.venv/bin/python -m pytest tests/e2e -q

.PHONY: workflow-test
workflow-test:
	@test -n "$(DEERFLOW_SRC)" || (echo "usage: make workflow-test DEERFLOW_SRC=/path/to/deer-flow" && exit 2)
	cd "$(DEERFLOW_SRC)/backend" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$$PWD/tests:$$PWD" .venv/bin/python -m pytest -c pyproject.toml -p no:cacheprovider --asyncio-mode=auto -q "$(CURDIR)/scripts/workflow_acceptance.py"

.PHONY: aio-sandbox-test
aio-sandbox-test:
	python3 scripts/harness-lab/aio_check.py
