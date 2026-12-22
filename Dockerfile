# Modified for Molnheim.
# The panel in one container: supervisord runs nginx, gunicorn, the job
# worker, the two console daemons and cron (conf/docker).
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS base

RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -qqy --no-install-recommends \
        ca-certificates \
        cron \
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
    && rm -rf /var/lib/apt/lists/*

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
# Runtime wheels and source archives are verified before installation.
RUN python3 -m venv venv \
    && venv/bin/pip install --no-cache-dir --require-hashes -r conf/runtime.lock \
    && venv/bin/pip uninstall -y pip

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
RUN mkdir -m 700 "$HOME" data && python conf/secret_generator.py > data/secret_key
CMD ["python", "manage.py", "test", "--noinput"]

FROM base
RUN ln -s /srv/molnheim /srv/webvirtcloud

# 4 gunicorn workers of 4 threads (about 140 MB each); docker-compose.override.yml can set another number
ENV GUNICORN_CMD_ARGS="--workers 4" MOLNHEIM_SETUP=1

COPY --from=build /srv/molnheim/venv venv
# Source checkouts can have a restrictive umask. Keep code root-owned and readable by www-data.
COPY . .
RUN rm -rf dev pyproject.toml docker-compose.yml && chmod -R a+rX .

# The code stays root's: the panel writes only to its data and backup
# directories (made its own at start). A key exists only for collectstatic.
RUN SECRET_KEY=build-only MOLNHEIM_LOG_FILE=/tmp/build.log venv/bin/python3 manage.py collectstatic --noinput \
    && rm -f /tmp/build.log  # the log handler makes the file at its first line only

COPY conf/docker/nginx.conf /etc/nginx/nginx.conf
COPY conf/docker/site.conf /etc/nginx/conf.d/
COPY conf/docker/supervisord.conf /etc/supervisor/supervisord.conf
COPY conf/docker/backup.cron /etc/cron.d/molnheim-backup
COPY conf/docker/start conf/docker/healthcheck /usr/local/bin/

RUN chmod 644 /etc/cron.d/molnheim-backup && chmod 755 /usr/local/bin/start /usr/local/bin/healthcheck

ARG MOLNHEIM_REVISION=unknown
ARG MOLNHEIM_CREATED=unknown
LABEL org.opencontainers.image.version="0.1" \
      org.opencontainers.image.revision="${MOLNHEIM_REVISION}" \
      org.opencontainers.image.source="https://github.com/frossmant/molnheim" \
      org.opencontainers.image.created="${MOLNHEIM_CREATED}"
RUN test "$(cat VERSION)" = 0.1 && printf '%s\n' "$MOLNHEIM_REVISION" > REVISION

EXPOSE 80
# the database, secret key and logs; SSH keys and TLS certificates for the
# computes; the daily backups
VOLUME ["/srv/molnheim/data", "/var/www/.ssh", "/var/www/.pki", "/srv/molnheim/backups"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["healthcheck"]

ENTRYPOINT ["start"]
CMD ["supervisord", "-c", "/etc/supervisor/supervisord.conf"]
