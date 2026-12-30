.PHONY: dev serve up down status test token token-show sync

sync:
	uv sync

up:
	uv run atrium up

down:
	uv run atrium down

status:
	uv run atrium status

dev:
	uv run atrium serve --reload

serve:
	uv run atrium serve

test:
	uv run pytest -v

token:
	uv run atrium token

token-show:
	uv run atrium token --show
