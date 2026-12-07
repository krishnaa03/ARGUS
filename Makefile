SHELL := /bin/bash
export PATH := /opt/homebrew/bin:$(PATH)
UV ?= uv
GO ?= go
COMPOSE ?= docker compose -f infra/docker-compose.yml $(if $(wildcard .env),--env-file .env,)
GO_MODULES := services cmd
RUN_ID ?= $(shell date -u +%Y%m%dT%H%M%SZ)

.PHONY: setup dev up down logs test test-go test-py test-integration lint lint-go lint-py format format-check \
        typecheck check bench e2e clean build-go migrate seed-machine

setup:
	$(UV) sync --python 3.12
	cd services && $(GO) mod download
	cd cmd && $(GO) mod download

dev: up
	$(COMPOSE) --profile infra --profile target --profile agents up --build -d --wait
	@echo "dashboard: http://localhost:8000  grafana: http://localhost:3000  prometheus: http://localhost:9090"

up:
	$(COMPOSE) --profile infra --profile target up --build -d --wait

down:
	$(COMPOSE) --profile infra --profile target --profile agents down -v --remove-orphans

logs:
	$(COMPOSE) --profile infra --profile target --profile agents logs -f --tail=200

migrate:
	$(UV) run argus-migrate

format:
	$(UV) run ruff format agents tests bench
	@for m in $(GO_MODULES); do (cd $$m && gofmt -w .); done

format-check:
	$(UV) run ruff format --check agents tests bench
	@for m in $(GO_MODULES); do (cd $$m && test -z "$$(gofmt -l .)" || (gofmt -l . && exit 1)); done

lint-py:
	$(UV) run ruff check agents tests bench

lint-go:
	@for m in $(GO_MODULES); do (cd $$m && golangci-lint run ./...) || exit 1; done

lint: lint-py lint-go

typecheck:
	$(UV) run mypy

test-py:
	$(UV) run pytest tests/unit --cov --cov-report=term --cov-report=xml --cov-fail-under=80

test-go:
	@for m in $(GO_MODULES); do (cd $$m && $(GO) test -race -coverprofile=coverage.out -covermode=atomic ./... && $(GO) tool cover -func=coverage.out | tail -1) || exit 1; done

test: test-py test-go

test-integration:
	$(UV) run pytest tests/integration -m integration --no-cov -p no:cacheprovider

check: format-check lint typecheck test

build-go:
	@mkdir -p bin
	cd cmd && $(GO) build -o ../bin/ ./...
	cd services && $(GO) build -o ../bin/ ./...

seed-machine:
	$(UV) run python bench/machine.py > bench/results/MACHINE.md

bench: seed-machine
	$(UV) run python bench/campaign.py --faults 510 --quiet-windows 60 --quiet-seconds 90 --cooldown 10 --resume --run-id $(RUN_ID)
	$(UV) run python bench/memory_ablation.py --classes container_kill,memory_leak,latency_injection --per-class 20 --run-id $(RUN_ID)

e2e:
	$(UV) run pytest tests/e2e -m e2e --no-cov -p no:cacheprovider $(if $(QUICK),--quick,)

clean:
	rm -rf .venv .pytest_cache .mypy_cache .ruff_cache htmlcov coverage.xml bin dist
	@for m in $(GO_MODULES); do rm -f $$m/coverage.out; done
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
