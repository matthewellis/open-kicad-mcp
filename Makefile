# SPDX-License-Identifier: Apache-2.0
#
# Shortcuts for common development commands. `make help` lists them.
# Everything runs through uv, with the KiCad sandbox on and the caller's KiCad and server
# settings cleared, so nothing can reach a KiCad the command did not start.

RUN := env -u VIRTUAL_ENV -u KICAD_API_SOCKET -u OKM_IPC_ENDPOINT OKM_TEST_SANDBOX=1 uv run

LOGS := $(CURDIR)/test-logs
# Parallel workers. Unit tests default to auto (one per CPU core). KiCad tests default to
# serial, since each worker starts its own KiCad: give WORKERS=4 on a quiet machine.
WORKERS ?=

BRIEF ?= ldo-breakout
DESIGN ?= sonde_xilinx
ARGS ?=

.DEFAULT_GOAL := help
.PHONY: help sync lint test test-kicad test-running harness prompt-eval prompt-eval-all prompt-eval-list \
	prompt-eval-show prompt-eval-review prompt-eval-briefs

help: ## List the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-20s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo ""
	@echo "  Variables: BRIEF=$(BRIEF)  DESIGN=$(DESIGN)  WORKERS=$(or $(WORKERS),auto for test / 0 for test-kicad)  ARGS='$(ARGS)'  RUN_DIR=<run folder>"
	@echo "  Example:   make prompt-eval BRIEF=led-blinker ARGS='--model sonnet'"

sync: ## Install the dependencies
	uv sync --all-extras

lint: ## ruff, formatting, pyright and the spec coverage check
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) pyright
	$(RUN) python scripts/check_coverage.py

test: ## Unit tests (no KiCad), in parallel; logs every test to test-logs/unit.log
	@mkdir -p $(LOGS); rm -f $(LOGS)/unit.log
	@echo "Watch it: tail -f $(LOGS)/unit.log    (still running: make test-running)"
	OKM_TEST_LOG=$(LOGS)/unit.log $(RUN) pytest -m "not kicad" --ignore=tests/real_world -q \
		-n $(or $(WORKERS),auto) --durations=15 $(ARGS)

test-kicad: ## Tests against sandboxed KiCad, serial unless WORKERS=n; logs to test-logs/kicad.log
	@mkdir -p $(LOGS); rm -f $(LOGS)/kicad.log
	@echo "Watch it: tail -f $(LOGS)/kicad.log    (still running: make test-running LOG=kicad)"
	OKM_TEST_LOG=$(LOGS)/kicad.log $(RUN) pytest -m kicad --ignore=tests/real_world -q \
		-n $(or $(WORKERS),0) --dist loadfile --durations=15 $(ARGS)

test-running: ## Tests started but not finished in the last run (LOG=unit or kicad)
	@awk '$$3 == "START" {run[$$4] = $$1 " " $$2} \
		$$3 ~ /^(PASSED|FAILED|SKIP|ERROR)$$/ {delete run[$$5]} \
		END {n = 0; for (t in run) {print run[t] "  " t; n++}; if (!n) print "none running"}' \
		$(LOGS)/$(or $(LOG),unit).log

harness: ## Every harness scenario
	$(RUN) python -m harness.runner $(ARGS)

prompt-eval: ## Claude builds BRIEF, then it is scored, drawn and reviewed
	$(RUN) python -m harness.prompt_eval $(BRIEF) $(ARGS)

prompt-eval-all: ## Every brief, one after another (one Claude session each)
	$(RUN) python -m harness.prompt_eval --all $(ARGS)

prompt-eval-list: ## List the briefs
	@$(RUN) python -m harness.prompt_eval --list

prompt-eval-show: ## Print the exact prompt for BRIEF; nothing runs
	@$(RUN) python -m harness.prompt_eval --show $(BRIEF) $(ARGS)

prompt-eval-review: ## Review an earlier run again: RUN_DIR=harness/runs/prompt-eval/<run>
	@test -n "$(RUN_DIR)" || (echo "give RUN_DIR=harness/runs/prompt-eval/<run>"; exit 2)
	$(RUN) python -m harness.prompt_eval --review $(RUN_DIR) $(ARGS)

prompt-eval-briefs: ## Write reference briefs for DESIGN from the reference library
	$(RUN) python -m harness.prompt_eval --write-briefs $(DESIGN) $(ARGS)
