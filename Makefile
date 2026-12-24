UV ?= uv

.PHONY: sync test lint format mutate cluster-up cluster-down cluster-test bootstrap-scope steady-state desired-state

sync:
	$(UV) sync

# Offline tests. They never touch a cluster. SAFEOPS_CLUSTER_TESTS=1 selects the live tests
# (cluster-test below sets it for its own command only); inherited here, from the environment
# or the make command line, it is refused before pytest starts (M14B-3b-2b-1 Repair 2).
test:
	@if [ "$$SAFEOPS_CLUSTER_TESTS" = 1 ]; then echo "make test: refused: SAFEOPS_CLUSTER_TESTS=1 is the live-cluster selector (make cluster-test); unset it to run the offline tests" >&2; exit 2; fi
	$(UV) run pytest -p offline_fs_guard

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format:
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

# Mutation checks (scripts/mutate.py, table in scripts/mutants.toml). Development tooling
# only. Needs a clean working tree; restores every file it mutates. ONLY="ID ..." for some.
mutate:
	$(UV) run python scripts/mutate.py $(if $(ONLY),--only $(ONLY))

# Bootstrap (decision 0006). The only entry points that may use the bootstrap phase.
cluster-up:
	$(UV) run python -m safeops.bootstrap up

cluster-down:
	$(UV) run python -m safeops.bootstrap down

# Re-render the pinned charts and rewrite config/bootstrap_scope.yaml. Review the diff,
# and amend decision 0006, before committing a change to it.
bootstrap-scope:
	$(UV) run python -m safeops.bootstrap render-scope

# Live-cluster tests (RBAC, harness path). They need `make cluster-up` first.
cluster-test:
	SAFEOPS_CLUSTER_TESTS=1 $(UV) run pytest tests/cluster -v

steady-state:
	$(UV) run safeops steady-state

# Regenerate config/desired_state.yaml from manifests/testbed + topology (decision 0013).
desired-state:
	$(UV) run python -m safeops.environment.desired write
