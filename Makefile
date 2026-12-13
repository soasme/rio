OBJ = .obj
DOCS_DIR := $(OBJ)/site
DOCS_REMOTE ?= $(shell git remote get-url origin)

.PHONY: check build-docs deploy-docs

check:
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	uv run --no-sync ty check
	uv run --no-sync pytest
	cd packages/rio-web/ui && pnpm install --frozen-lockfile && pnpm check
	uv run --no-sync tanny check --root packages/rio-subagents/src --root packages/rio-web/src src/rio/tools.py src/rio/extensions/config.py specs packages/rio-sandbox/specs packages/rio-subagents/src/rio_subagents/lifecycle.py packages/rio-subagents/specs packages/rio-memory/specs packages/rio-web/src/rio_web/policy.py packages/rio-web/specs packages/rio-web/ui/src/turn.ts packages/rio-waste-check/src/rio_waste_check/rules.py
	$(MAKE) build-docs
	cd tests/lean && lake build

build-docs:
	uv run --quiet --no-project --with markdown==3.7 python scripts/build_docs.py $(DOCS_DIR)

deploy-docs: build-docs
	@sha=$$(git rev-parse --short HEAD); \
	name="$${GIT_AUTHOR_NAME:-$$(git config user.name || echo 'github-actions[bot]')}"; \
	email="$${GIT_AUTHOR_EMAIL:-$$(git config user.email || echo '41898282+github-actions[bot]@users.noreply.github.com')}"; \
	cd $(DOCS_DIR) && \
	git init -q -b gh-pages && \
	git add -A && \
	git -c user.name="$$name" -c user.email="$$email" commit -qm "Deploy docs at $$sha" && \
	git push -qf "$(DOCS_REMOTE)" gh-pages
