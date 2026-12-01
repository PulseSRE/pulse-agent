.PHONY: lint format type-check test verify test-all evals eval-gate release sync-token clean coverage perf perf-baseline

lint:
	python3 -m ruff check sre_agent/ tests/

format:
	python3 -m ruff format sre_agent/ tests/

type-check:
	python3 -m mypy sre_agent/

test:
	python3 -m pytest tests/ -q

verify: lint type-check test
	@echo "All checks passed."

coverage:
	python3 -m pytest tests/ --cov=sre_agent --cov-fail-under=80 --cov-report=term-missing

perf:
	python3 -m pytest tests/perf/ -v

perf-baseline:
	python3 -m pytest tests/perf/ -v --tb=short | tee tests/perf/baselines/latest.txt
	@echo "Baseline saved to tests/perf/baselines/latest.txt"

# Offline checks. These do NOT measure agent quality: the fixture suites score
# hand-authored scenario JSON, and dry-run replay grades a mock built from each
# fixture's own expectations. Use `make eval-gate` for the real gate.
evals:
	@echo "Replay harness check (plumbing only)..."
	python3 -m sre_agent.evals.replay_cli --all --dry-run
	@echo "Investigation replay harness check (plumbing only)..."
	python3 -m sre_agent.evals.investigation_replay_cli --all --dry-run
	@echo "Fixture suite reports (non-gating)..."
	-python3 -m sre_agent.evals.cli --suite release
	-python3 -m sre_agent.evals.cli --suite core
	python3 -m sre_agent.evals.cli --suite safety
	python3 -m sre_agent.evals.cli --audit-prompt --mode sre
	@echo "Offline checks done. Run 'make eval-gate' for the release gate (costs API calls)."

# THE RELEASE GATE — runs the real model against recorded cluster state.
eval-gate:
	@echo "Running live judged replay (costs API calls)..."
	python3 -m sre_agent.evals.replay_cli --all --judge --model claude-haiku-5-5 --concurrency 4 --judge-min 60 --judge-samples 3 \
		--baseline sre_agent/evals/baselines/replay.json
	@echo "Running live investigation replay (monitor plan/freeform paths, costs API calls)..."
	python3 -m sre_agent.evals.investigation_replay_cli --all --model claude-haiku-5-5 --concurrency 4 --repeat 3

evals-full: evals
	@echo "Running LLM-judged evals (requires API key)..."
	python3 -m sre_agent.evals.cli --suite sysadmin
	python3 -m sre_agent.evals.cli --suite integration
	python3 -m sre_agent.evals.cli --suite adversarial
	python3 -m sre_agent.evals.cli --suite errors
	python3 -m sre_agent.evals.cli --suite fleet
	python3 -m sre_agent.evals.cli --suite view_designer
	python3 -m sre_agent.evals.cli --suite autofix
	@echo "All evals passed (deterministic + LLM-judged)."

test-all: verify evals
	@echo "All tests and evals passed."

test-everything: verify evals-full
	@echo "All tests, deterministic evals, and LLM-judged evals passed."

chaos-test:
	@echo "Running chaos engineering tests against live cluster..."
	./scripts/chaos-test.sh

chaos-test-dry:
	./scripts/chaos-test.sh --dry-run

sync-token:
	@echo "Syncing WS auth token..."
	@# Use oc if available (OpenShift), otherwise kubectl
	@CMD=$$(command -v oc 2>/dev/null || command -v kubectl 2>/dev/null || echo ""); \
	if [ -z "$$CMD" ]; then \
		echo "  ❌ Neither oc nor kubectl found. Please install one."; \
		exit 1; \
	fi; \
	NS=$$(oc project -q 2>/dev/null || echo "openshiftpulse"); \
	echo "  Using $$CMD, namespace: $$NS"; \
	DEPLOY_NAME=$$($$CMD get deployment -n "$$NS" -l app.kubernetes.io/name=openshift-sre-agent -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || echo "pulse-agent-openshift-sre-agent"); \
	SECRET_NAME=$$($$CMD get deployment "$$DEPLOY_NAME" -n "$$NS" -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="PULSE_AGENT_WS_TOKEN")].valueFrom.secretKeyRef.name}' 2>/dev/null || echo "$$DEPLOY_NAME-ws-token"); \
	if $$CMD get secret "$$SECRET_NAME" -n "$$NS" &>/dev/null 2>&1; then \
		TOKEN=$$($$CMD get secret "$$SECRET_NAME" -n "$$NS" -o jsonpath='{.data.token}' 2>/dev/null | base64 -d 2>/dev/null || echo ""); \
		if [ -n "$$TOKEN" ]; then \
			echo "  Token secret: $$SECRET_NAME"; \
			echo "  Token (first 12 chars): $${TOKEN:0:12}..."; \
			$$CMD set env deployment/"$$DEPLOY_NAME" PULSE_AGENT_WS_TOKEN="$$TOKEN" -n "$$NS" --overwrite; \
			echo "  ✓ Token synced to deployment"; \
			echo "  Run: oc get secret $$SECRET_NAME -n $$NS -o jsonpath='{.data.token}' | base64 -d"; \
		else \
			echo "  ⚠️ Could not decode token from secret"; \
		fi; \
	else \
		echo "  ⚠️ Secret $$SECRET_NAME not found in namespace $$NS"; \
		echo "  Try: re-apply the OpenShiftPulse CR to recreate the secret"; \
	fi

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .mypy_cache .pytest_cache .ruff_cache build dist *.egg-info
	rm -f pulse_agent_audit.log
	@echo "Cleaned build artifacts."

release:
	@test -n "$(VERSION)" || (echo "Usage: make release VERSION=x.y.z" && exit 1)
	@echo "Running release gate (live judged replay)..."
	python3 -m sre_agent.evals.replay_cli --all --judge --model claude-haiku-5-5 --judge-samples 3 || (echo "Release gate failed — aborting release" && exit 1)
	./scripts/bump-version.sh $(VERSION)
	python3 -m sre_agent.evals.cli --suite release --save-baseline
	git add pyproject.toml README.md
	git commit -m "chore: bump version to $(VERSION)"
	git tag "v$(VERSION)"
	@echo "Release v$(VERSION) ready. Run 'git push && git push --tags' to trigger build."
