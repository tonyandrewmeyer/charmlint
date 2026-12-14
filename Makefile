.DEFAULT_GOAL := help

.PHONY: help lint ruff-check ruff-format-check typecheck format test test-network rules-doc rules-doc-check corpus charmcraft-schemas charmcraft-schemas-check charmcraft-differential docs lock lock-check

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

# Extra arguments for pytest, for example: make test PYTEST_ARGS="--maxfail=1 -q"
PYTEST_ARGS ?=

# The checkout to measure, where the findings go, and extra arguments for
# tools/corpus_run.py, for example: make corpus CORPUS_ARGS="--limit 20"
CORPUS_CHECKOUT ?= .
CORPUS_OUT ?= corpus-findings.jsonl
CORPUS_ARGS ?=

lint: ruff-check ruff-format-check typecheck rules-doc-check lock-check  ## Everything CI's lint job runs: ruff, ty, and the rule reference and lock checks

ruff-check:  ## Check for lint errors with ruff
	uv run --group dev ruff check

ruff-format-check:  ## Check formatting with ruff
	uv run --group dev ruff format --check

typecheck:  ## Type-check with ty
	uv run --group dev ty check

format:  ## Apply safe lint fixes, then format code with ruff
	uv run --group dev ruff check --fix
	uv run --group dev ruff format

test:  ## Run unit tests
	uv run --group dev pytest --cov=charmlint --cov-report=term-missing $(PYTEST_ARGS)

test-network:  ## Run the tests that need internet access (reference URLs)
	uv run --group dev pytest -m network

rules-doc:  ## Regenerate docs/reference/rules.md from the rule registry
	uv run python tools/generate_rules_doc.py

rules-doc-check:  ## Fail if docs/reference/rules.md is out of date
	uv run python tools/generate_rules_doc.py --check

corpus:  ## Run every rule over the hyrum charm cache and write the findings as JSON lines
	uv run --no-project --python 3.14 --with pyyaml python -I tools/corpus_run.py \
		--checkout $(CORPUS_CHECKOUT) --out $(CORPUS_OUT) $(CORPUS_ARGS)

# The Charmcraft release to vendor the schemas from; empty means the latest on PyPI.
CHARMCRAFT_VERSION ?=

charmcraft-schemas:  ## Vendor Charmcraft's JSON schemas (CHARMCRAFT_VERSION, default the latest release)
	python3 tools/sync_charmcraft_schemas.py $(if $(CHARMCRAFT_VERSION),--version $(CHARMCRAFT_VERSION))

charmcraft-schemas-check:  ## Fail if the vendored Charmcraft schemas differ from the release
	python3 tools/sync_charmcraft_schemas.py --check $(if $(CHARMCRAFT_VERSION),--version $(CHARMCRAFT_VERSION))

charmcraft-differential:  ## Compare charmlint's charmcraft.yaml validation with Charmcraft's models over the corpus
	uv run --no-project --python 3.12 \
		--with charmcraft==$(or $(CHARMCRAFT_VERSION),$(shell python3 -c 'import json; print(json.load(open("src/charmlint/_schemas/source.json"))["charmcraft"])')) \
		--with-editable . python -I tools/charmcraft_differential.py \
		--known tools/charmcraft_differential_known.json --out charmcraft-differential.jsonl $(CORPUS_ARGS)

docs: rules-doc  ## Regenerate docs/reference/rules.md, then build the documentation site
	$(MAKE) -C docs html

lock:  ## Refresh uv.lock
	uv lock

lock-check:  ## Fail if uv.lock is out of date
	uv lock --check
