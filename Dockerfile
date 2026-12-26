# Modified for Molnheim.
# The panel in one container: supervisord runs nginx, gunicorn, the job
# worker, the two console daemons and cron (conf/docker).
FROM docker.io/library/ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS base

# The base image is a fixed one: the security updates since then are installed here. Its service manager
# (pebble) is not used, supervisord is.
RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -qqy --no-install-recommends \
    && DEBIAN_FRONTEND=noninteractive apt-get install -qqy --no-install-recommends \
        ca-certificates \
        cron \
        ipmitool \
        libldap2 \
        libsasl2-modules \
        libvirt0 \
        nginx \
        openssl \
        openssh-client \
        postgresql-client \
        python3 \
        supervisor \
        tzdata \
    && rm -rf /var/lib/apt/lists/* /usr/bin/pebble

WORKDIR /srv/molnheim

# Compilers and headers for libvirt-python and python-ldap stay in this stage.
FROM base AS build

RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -qqy --no-install-recommends \
        gcc \
        libldap2-dev \
        libsasl2-dev \
        libssl-dev \
        libvirt-dev \
        pkg-config \
        python3-dev \
        python3-venv \
        zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

COPY conf/requirements.txt conf/requirements-ldap.txt conf/runtime.lock conf/
# Runtime wheels and source archives are verified before installation. python-ldap brings its own test
# server with private keys that everyone has.
RUN python3 -m venv venv \
    && venv/bin/pip install --no-cache-dir --require-hashes -r conf/runtime.lock \
    && venv/bin/pip uninstall -y pip \
    && rm -rf venv/lib/python3*/site-packages/slapdtest

# Linux test environment. BuildKit skips this stage for the runtime image.
FROM build AS test
RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends g++ gettext nodejs \
    && rm -rf /var/lib/apt/lists/*
COPY dev/requirements.txt dev/requirements.txt
RUN venv/bin/python -m ensurepip \
    && venv/bin/python -m pip install -r dev/requirements.txt
RUN venv/bin/python -m pip install --upgrade "pip>=26.2"
ENV PATH="/srv/molnheim/venv/bin:${PATH}" HOME=/tmp/molnheim-home
WORKDIR /tmp/molnheim
RUN chown www-data:www-data .
COPY --chown=www-data:www-data . .
USER www-data
RUN mkdir -m 700 "$HOME" data config && python conf/secret_generator.py > config/secret_key
CMD ["python", "manage.py", "test", "--noinput"]

FROM base

# 4 gunicorn workers of 4 threads (about 140 MB each); docker-compose.override.yml can set another number
ENV GUNICORN_CMD_ARGS="--workers 4" MOLNHEIM_SETUP=1 MOLNHEIM_REQUIRE_HOST_KEY=1

COPY --from=build /srv/molnheim/venv venv
# Source checkouts can have a restrictive umask. Keep code root-owned and readable by www-data.
COPY . .
RUN rm -rf dev deploy pyproject.toml docker-compose.yml && chmod -R a+rX .

# The code stays root's: the panel writes only to its data and backup
# directories (made its own at start). A key exists only for collectstatic.
RUN SECRET_KEY=build-only MOLNHEIM_LOG_FILE=/tmp/build.log venv/bin/python3 manage.py collectstatic --noinput \
    && rm -f /tmp/build.log  # the log handler makes the file at its first line only

COPY conf/docker/nginx.conf /etc/nginx/nginx.conf
COPY conf/docker/site.conf /etc/nginx/conf.d/
COPY conf/docker/supervisord.conf /etc/supervisor/supervisord.conf
COPY conf/docker/backup.cron /etc/cron.d/molnheim-backup
COPY conf/docker/molnheim conf/docker/start conf/docker/healthcheck /usr/local/bin/

RUN chmod 644 /etc/cron.d/molnheim-backup && chmod 755 /usr/local/bin/molnheim /usr/local/bin/start /usr/local/bin/healthcheck

ARG MOLNHEIM_REVISION=unknown
ARG MOLNHEIM_CREATED=unknown
LABEL org.opencontainers.image.version="0.1" \
      org.opencontainers.image.revision="${MOLNHEIM_REVISION}" \
      org.opencontainers.image.source="https://github.com/frossmant/molnheim" \
      org.opencontainers.image.created="${MOLNHEIM_CREATED}"
RUN test "$(cat VERSION)" = 0.1 && printf '%s\n' "$MOLNHEIM_REVISION" > REVISION

EXPOSE 80 443
VOLUME ["/srv/molnheim/config", "/srv/molnheim/data", "/srv/molnheim/runtime-logs", "/srv/molnheim/backups"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["healthcheck"]

ENTRYPOINT ["start"]
CMD ["supervisord", "-c", "/etc/supervisor/supervisord.conf"]
