.PHONY: setup test lint

setup: .venv/.installed

.venv/.installed: pyproject.toml
	python3 -m venv --upgrade-deps .venv
	.venv/bin/pip install --quiet -e '.[dev]'
	touch $@

test: setup
	.venv/bin/pytest

lint: setup
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .
	.venv/bin/flake8 shiftctl tests
