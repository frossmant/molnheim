<!-- Modified for Molnheim. -->
# Contributing to Molnheim

Use Linux containers. Keep changes small, add tests and update the relevant [documentation](doc/install.md). Keep version **0.1** and list new features in the [changelog](changelog.md).

## Run locally

From a clean checkout with Docker Compose, start an isolated panel at [localhost:8088](http://127.0.0.1:8088).

```sh
export COMPOSE_PROJECT_NAME=molnheim-dev MOLNHEIM_CONTAINER=molnheim-dev
export MOLNHEIM_BIND=127.0.0.1:8088 MOLNHEIM_IMAGE=molnheim:dev
docker compose up -d --build --wait
docker compose exec molnheim cat config/setup_token
```

Complete first-run setup once. Run `docker compose down` in the same shell to stop the panel and keep its volumes.

## Test changes

```sh
docker build --target test -t molnheim-test .
docker run --rm --init -e SECRET_KEY=test molnheim-test python manage.py test --parallel 4 --noinput
docker run --rm molnheim-test ruff check .
sh dev/test-offline-install.sh
```

When dependencies change, regenerate [the runtime lock](conf/runtime.lock) using the command in its header. Review the diff and build both supported architectures. Keep translated messages and compiled catalogs in sync.

## Look at it

`python dev/demo.py /tmp/demo` fills a new folder with invented hosts, VMs, backups and graphs, and serves the panel on `http://127.0.0.1:8123` (user and password `demo`). The hosts are libvirt's test driver, so nothing is connected to. No worker runs, so jobs wait. `--lost` shows a host that failed.

`python dev/pictures.py` takes the website's pictures of that panel. Keep every name in it invented: the pictures are published.

## Before tagging

Run `sh dev/offline-check.sh docker` or `sh dev/offline-check.sh podman` on a connected build host. The script builds an image and a temporary tracing layer, then runs the panel without networking. It checks HTTPS, login, main pages, certificate replacement and attempted external connections. See [offline packaging](deploy/offline/README.md).
