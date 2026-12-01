COMPOSE = docker compose --env-file deploy/containers/stack.env
.PHONY: config build up down migrate shell worker logs smoke
config:
	$(COMPOSE) config --quiet
build:
	$(COMPOSE) build web general-worker vision-worker
up:
	$(COMPOSE) up -d --build --wait
down:
	$(COMPOSE) down
migrate:
	$(COMPOSE) run --rm initialize python manage.py migrate --noinput
shell:
	$(COMPOSE) exec web python manage.py shell
worker:
	$(COMPOSE) logs -f general-worker vision-worker
logs:
	$(COMPOSE) logs -f --tail=100
smoke:
	$(COMPOSE) exec -e ALLOW_DISPOSABLE_STACK_SMOKE=1 web python deploy/containers/smoke.py
