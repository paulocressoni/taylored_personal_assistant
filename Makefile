# Makefile — taylored_personal_assistant
# Dev + prod workflow for the local stack (M12) and the GHCR-published
# images (M23). Run from the repo root.
#   make cli            -> dev by default
#   ENV=prod make cli   -> prod config
# Requires GNU make + a POSIX shell (Linux / WSL / Git Bash on Windows).

SHELL := /bin/bash
BACKEND := backend
ENV ?= dev
MSG ?=

# --- App version (single source: backend/app/_version.py) ---------------
# APP_VERSION feeds compose's ${APP_VERSION}. Local dev images fall back to
# `latest`; PROD REQUIRES a concrete version and never deploys :latest
# (golden rule: the git tag IS the image tag IS the deployed version).
APP_VERSION := $(shell sed -n 's/.*__version__ = "\(.*\)".*/\1/p' backend/app/_version.py)
export APP_VERSION

.PHONY: config cli test lint types dev-local dev-up dev-up-light dev-down dev-logs dev-ps prod-pull prod-up prod-down prod-logs prod-ps soak-up soak-preflight soak-stop soak-down soak-status soak-runs soak-meta soak-report soak-forced-close

config:
	cd $(BACKEND) && ENV=$(ENV) uv run python -m app.core.cli

cli:
	cd $(BACKEND) && ENV=$(ENV) uv run python -m app.graph.cli "$(MSG)"

test:
	cd $(BACKEND) && ENV=$(ENV) uv run pytest

lint:
	cd $(BACKEND) && uv run ruff check .
	cd $(BACKEND) && uv run ruff format --check .
	cd frontend && npm run lint
	cd frontend && npx prettier --check .

types:
	cd $(BACKEND) && uv run mypy app

# --- Local (non-Docker) uvicorn — the pre-M12 quick dev loop ---
dev-local:
	cd $(BACKEND) && ENV=$(ENV) uv run uvicorn app.main:app --reload

# --- Compose overlay plumbing (M12, M28) ---------------------------------
# base.yml + an overlay are merged by Compose; --env-file feeds the
# ${VAR:?...} secrets used by the Langfuse services. Each environment reads
# its OWN secrets file, so dev and prod never share values (M28):
#   dev  -> infra/compose/.env.dev   (copy of .env.dev.example)
#   prod -> infra/compose/.env.prod  (copy of .env.prod.example)
#   dev overlay  = docker-compose.dev.yml  -> BUILD from source, hot reload
#   prod overlay = docker-compose.prod.yml -> PULL the GHCR images, never build
COMPOSE_DIR := infra/compose
# Each environment pins its OWN project name via -p (overrides base.yml's
# neutral `name:`), so dev/prod volumes, networks and container names never
# collide and they NEVER share conversation data.
COMPOSE_DEV := docker compose -p taylored-assistant-dev -f $(COMPOSE_DIR)/docker-compose.base.yml -f $(COMPOSE_DIR)/docker-compose.dev.yml --env-file $(COMPOSE_DIR)/.env.dev
COMPOSE_PROD := docker compose -p taylored-assistant-prod -f $(COMPOSE_DIR)/docker-compose.base.yml -f $(COMPOSE_DIR)/docker-compose.prod.yml --env-file $(COMPOSE_DIR)/.env.prod

# ============================ DEV ============================
# THE M12 command: whole stack (backend + frontend + Langfuse + DBs), built
# from source. The frontend builds its `dev` Dockerfile target (hot reload).
dev-up:
	$(COMPOSE_DEV) --profile observability up --build -d --wait

# Same stack WITHOUT Langfuse (lighter/faster; observability skipped).
dev-up-light:
	$(COMPOSE_DEV) up --build -d --wait

# IMPORTANT: every lifecycle target carries --profile observability, including
# the ones that STOP things. `docker compose down` only acts on the services in
# the active model, so without the profile it removes backend/frontend/app-db
# and leaves the six Langfuse containers running. `ps` shows them either way,
# which is what makes the mistake invisible. (Leftovers from a profile-less
# run: add --remove-orphans once.)
dev-down:
	$(COMPOSE_DEV) --profile observability down

dev-logs:
	$(COMPOSE_DEV) --profile observability logs -f

dev-ps:
	$(COMPOSE_DEV) --profile observability ps

# ============================ SOAK ============================
# A soak runs THIS WORKING TREE's backend behind the prod URL, because the
# flashed satellite's URI is compile-time and reflashing it would end the
# baseline the soak exists to compare against. See docs/soak.md and
# infra/compose/docker-compose.soak.yml.
#
# The frontend stays the released image: it owns :8080 and already proxies
# /ws. Only the backend is rebuilt.
#
# WARNING: soak-up RECREATES the backend container, so it also ends any capture
# already following it. That is fine as the first step of a soak and wrong in
# the middle of one — check `make soak-status` before you run it.
# Every soak knob is exported, because a variable defined in a makefile does
# NOT reach a recipe's environment — only `export` or a command-line assignment
# does. `make soak-up SOAK_SATELLITE=0` therefore works with no extra plumbing.
export SOAK_DIR ?= $(HOME)/wake-soak
export SOAK_SATELLITE ?= 1
export SOAK_SATELLITE_PORT ?=
export SOAK_APPEND ?= 0
# Each capture gets its own directory under $(SOAK_DIR), named after the moment
# it started, so two soaks can never overwrite or interleave each other's logs
# and a file name always names the run it belongs to. `$(SOAK_DIR)/current` is
# the pointer the other targets read; set RUN=<name> to address an older one.
RUN ?= $(shell cat $(SOAK_DIR)/current 2>/dev/null)
export RUN
SOAK_RUN_DIR := $(SOAK_DIR)/$(RUN)
SOAK_IMAGE := taylored-assistant-backend:soak-local
SOAK_BACKEND := taylored-assistant-prod-backend-1
# Soak #2 runs a new firmware build by definition, so compare must accept the
# version change. Set ALLOW_FIRMWARE_CHANGE=1 when diffing against the
# pre-F1 baseline. FORCED_CLOSE_AT normally comes from META (see
# soak-forced-close); set it only to override the recorded timestamp.
ALLOW_FIRMWARE_CHANGE ?=
FORCED_CLOSE_AT ?=
COMPOSE_SOAK := docker compose -p taylored-assistant-prod \
  -f $(COMPOSE_DIR)/docker-compose.base.yml \
  -f $(COMPOSE_DIR)/docker-compose.prod.yml \
  -f $(COMPOSE_DIR)/docker-compose.soak.yml \
  --env-file $(COMPOSE_DIR)/.env.prod
# The access logs print the shared key on every /ws/voice URL (the satellite
# uses the ?api_key= fallback), so every capture is filtered on the way in.
SOAK_REDACT := s/\\(api_key=\\)[^ &"]*/\\1REDACTED/g

# Checks only — nothing is built and no toolchain is loaded, so a detached
# board or an existing capture costs a second instead of a full image build.
# Runs as a prerequisite, i.e. BEFORE the build.
soak-preflight:
	@bash $(BACKEND)/scripts/soak_collectors.sh preflight

soak-up: soak-preflight
	$(COMPOSE_SOAK) build backend
	$(COMPOSE_SOAK) --profile observability up -d --no-build --wait
	@# nginx reads the mounted config only at start, and compose does not see a
	@# file-only change: restart it so the previous soak's format cannot persist.
	$(COMPOSE_SOAK) restart frontend
	@$(MAKE) --no-print-directory soak-meta
	@bash $(BACKEND)/scripts/soak_collectors.sh start
	@echo ""
	@echo "soak running. Stop the capture with 'make soak-stop', or stop everything"
	@echo "this target started — capture and stack — with 'make soak-down'."

# Stops the capture and leaves the stack running — use it mid-soak to freeze the
# window, or when you want to keep using the assistant afterwards.
soak-stop:
	@bash $(BACKEND)/scripts/soak_collectors.sh stop
	@echo "soak-stop: the stack is still up. To stop it too: make soak-down"

# Undoes `soak-up`: stops the capture AND the stack it started.
#
# Not every stack: if one was already running when the soak began, it belongs to
# the operator and taking it down would stop something nobody asked us to stop.
# preflight records which case this is in $(SOAK_DIR)/stack.owner, and the reason
# is printed either way. Volumes are never removed — that is the conversation
# data the soak exists to produce.
soak-down:
	@bash $(BACKEND)/scripts/soak_collectors.sh stop
	@owner=$$(bash $(BACKEND)/scripts/soak_collectors.sh stack-state); \
	if [ "$$owner" = preexisting ] && [ "$${SOAK_FORCE_STACK_DOWN:-0}" != 1 ]; then \
	  echo "soak-down: the stack was already running before this soak — leaving it up."; \
	  echo "           stop it yourself with: make prod-down"; \
	  echo "           (SOAK_FORCE_STACK_DOWN=1 make soak-down stops it anyway)"; \
	else \
	  echo "soak-down: stopping the stack this soak started (volumes are kept)"; \
	  $(COMPOSE_SOAK) --profile observability down; \
	  rm -f $(SOAK_DIR)/stack.owner; \
	fi

soak-status:
	@echo "repo     : $(shell git rev-parse --short HEAD)$(shell git diff --quiet || echo ' (dirty)')"
	@echo "soak dir : $(SOAK_DIR)"
	@echo "backend  : $(shell docker inspect -f '{{.Id}}' $(SOAK_BACKEND) 2>/dev/null | cut -c1-12 || echo 'not running')"
	@echo "image    : $(shell docker inspect -f '{{.Image}}' $(SOAK_BACKEND) 2>/dev/null | cut -c8-19 || echo '-')"
	@test -f $(SOAK_RUN_DIR)/META && sed 's/^/meta     : /' $(SOAK_RUN_DIR)/META || echo "meta     : none (run make soak-up)"
	@bash $(BACKEND)/scripts/soak_collectors.sh status

# Every capture, newest first, with the firmware it ran.
soak-runs:
	@bash $(BACKEND)/scripts/soak_collectors.sh runs

# The script owns META: it refuses to truncate while a capture is running, so
# the facts `start` appended cannot be lost by re-running this target.
soak-meta:
	@bash $(BACKEND)/scripts/soak_collectors.sh meta
	@echo "META written to $(SOAK_RUN_DIR)/META"

# Records the moment, THEN restarts: the report excludes sessions and raw
# transport lines ending within 120 s of it, so a successful run cannot fail
# the acceptance on the deliberate disconnect. `restart` keeps the container
# id, which is what `docker logs -f` is following.
soak-forced-close:
	@bash $(BACKEND)/scripts/soak_collectors.sh meta forced-close
	$(COMPOSE_SOAK) restart backend
	@echo "forced close recorded; the capture keeps following the backend container"

# SINCE is only needed for a server-only capture that has no META; the tool
# otherwise reads capture_started_utc from META rather than trusting a retyped
# timestamp.
# No arguments needed after a soak: the window end comes from the
# capture_ended_utc that `make soak-stop` recorded. UNTIL, SINCE and COMPARE are
# overrides — UNTIL to freeze an earlier moment of a running capture, COMPARE to
# diff this report against another run's report.json.
soak-report:
	@test -d $(SOAK_RUN_DIR) || \
	  { echo "soak-report: no run at $(SOAK_RUN_DIR) — see 'make soak-runs', or pass RUN=<name>"; \
	    exit 1; }
	cd $(BACKEND) && uv run python scripts/soak_report.py --dir $(SOAK_RUN_DIR) \
	  $(if $(UNTIL),--until "$(UNTIL)",) $(if $(SINCE),--since "$(SINCE)",) \
	  $(if $(COMPARE),--compare "$(COMPARE)",) \
	  $(if $(ALLOW_FIRMWARE_CHANGE),--allow-firmware-change,) \
	  $(if $(FORCED_CLOSE_AT),--forced-close-at "$(FORCED_CLOSE_AT)",)

# ============================ PROD ============================
# Runs the CI-published GHCR images pinned to :$(APP_VERSION) — nothing is
# built from source. Requires the release images to exist on GHCR (a tagged
# release was published) and this box to be logged in to ghcr.io.
# NOTE: dev/prod run under SEPARATE project names (taylored-assistant-dev /
# taylored-assistant-prod, set above) so volumes/network/containers never
# collide and conversation data is never shared. Both can even run at once
# (prod publishes :8080 + :3000; dev uses 8000/5173/3000).
# NOTE: local dev images are tagged taylored-assistant-*; prod pulls the
# published taylored-personal-assistant-{backend,frontend} from GHCR.
# NOTE: prod reads its secrets from infra/compose/.env.prod (never .env.dev).

# Pull the exact release images (never :latest). --profile observability
# includes the Langfuse stack (M28) — without it `pull` silently skips those
# services and prod-up would have nothing to start.
prod-pull:
	$(COMPOSE_PROD) --profile observability pull

# Pull + run the release. --no-build guarantees we never compile locally.
# --profile observability brings up the full Langfuse stack on prod (M28).
prod-up:
	$(COMPOSE_PROD) --profile observability pull
	$(COMPOSE_PROD) --profile observability up -d --no-build --wait

# See the note above dev-down: `down` MUST carry the profile or the Langfuse
# containers survive the teardown. This is the prod half of that rule.
prod-down:
	$(COMPOSE_PROD) --profile observability down

prod-logs:
	$(COMPOSE_PROD) --profile observability logs -f

prod-ps:
	$(COMPOSE_PROD) --profile observability ps
