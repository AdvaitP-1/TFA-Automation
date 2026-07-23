.PHONY: build build-go build-py test test-go test-py lint lint-go lint-py clean

build: build-go build-py

build-go:
	@mkdir -p bin
	cd go && $(MAKE) build

build-py:
	pip install -e ".[dev]"

test: test-go test-py

test-go:
	cd go && $(MAKE) test

test-py:
	pytest tests/ -v

lint: lint-go lint-py

lint-go:
	cd go && go vet ./...

lint-py:
	ruff check src/

clean:
	cd go && $(MAKE) clean
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .mypy_cache
