# Verified Recovery Agent — task runner (macOS / Linux / Git-Bash).
# Windows PowerShell users: use ./run.ps1 <command> instead.

PY := $(CURDIR)/backend/.venv/bin/python
# Fall back to the Windows venv layout if the POSIX one is absent (Git-Bash on Windows).
ifeq ($(wildcard $(PY)),)
ifneq ($(wildcard backend/.venv/Scripts/python.exe),)
PY := $(CURDIR)/backend/.venv/Scripts/python.exe
endif
endif
BACKEND_PORT ?= 8000
FRONTEND_PORT ?= 3000
export BACKEND_URL := http://127.0.0.1:$(BACKEND_PORT)
export VRA_FRONTEND_ORIGIN ?= http://localhost:$(FRONTEND_PORT)

.PHONY: install install-deps dev backend frontend seed reset demo eval test help
.DEFAULT_GOAL := help

help:
	@echo "make install   - install backend (editable+dev) and frontend deps"
	@echo "make dev        - run backend (:8000) in background + frontend (:3000, hot-reload)"
	@echo "make backend    - run only the backend (hot-reload)"
	@echo "make frontend   - run only the frontend (hot-reload)"
	@echo "make seed|reset|demo|eval - database / scenario commands"
	@echo "make test       - backend (pytest) + frontend (vitest)"

install:
	test -x "$(PY)" || python3 -m venv backend/.venv
	$(MAKE) install-deps

install-deps:
	cd backend && $(PY) -m pip install -c requirements.lock -e ".[dev]"
	cd frontend && npm ci

backend:
	cd backend && $(PY) -m uvicorn app.main:app --reload --host 127.0.0.1 --port $(BACKEND_PORT)

frontend:
	cd frontend && npx next dev -p $(FRONTEND_PORT)

# Backend in the background, frontend in the foreground (one command, both hot-reload).
dev:
	cd backend && $(PY) -m uvicorn app.main:app --reload --host 127.0.0.1 --port $(BACKEND_PORT) & \
	  cd frontend && npx next dev -p $(FRONTEND_PORT)

seed:
	cd backend && $(PY) -m app.cli seed
reset:
	cd backend && $(PY) -m app.cli reset
demo:
	cd backend && $(PY) -m app.cli demo
eval:
	cd backend && $(PY) -m app.cli eval

test:
	cd backend && $(PY) -m pytest
	cd frontend && npm test
