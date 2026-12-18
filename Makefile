.PHONY: install test lint eval run up down

install:
	pip install -e ".[dev,otel]"

lint:
	ruff check . && mypy app

test:
	pytest -q

eval:
	python -m evals.run_eval

run:
	uvicorn app.main:app --reload

up:
	docker compose up --build -d

down:
	docker compose down -v
