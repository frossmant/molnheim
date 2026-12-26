<!-- Modified for Molnheim. -->
<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/brand/logo-dark.svg">
    <img alt="Molnheim" src="static/brand/logo.svg" width="420">
  </picture>
</h1>

Molnheim is a web interface for managing KVM hosts and virtual machines through libvirt. You can create VMs, open their consoles, manage storage and networks, and schedule backups from your browser.

**Molnheim only supports container deployments.** Use Docker Compose on Linux or the [air-gapped kit](deploy/offline/README.md) with Docker or Podman, including Docker on Synology DSM. The KVM hosts it manages can be separate machines.

## Deploy with Docker Compose

Use Docker Engine with Docker Compose v2.24 or newer. Compose creates four named volumes by default. To [choose host folders or volume names](doc/install.md#storage), configure `.env` before the first start. For a fresh installation after the [0.1 image](https://github.com/frossmant/molnheim/pkgs/container/molnheim) is published, run these commands on the Docker host.

```bash
mkdir molnheim && cd molnheim
curl -fsSL https://raw.githubusercontent.com/frossmant/molnheim/master/compose.image.yml -o compose.yaml
docker compose up -d --wait
docker compose exec molnheim cat config/setup_token
```

To build from source, use Git and Docker BuildKit in a separate directory.

```bash
git clone https://github.com/frossmant/molnheim.git
cd molnheim
cp .env.example .env
chmod 600 .env
docker compose up -d --wait
docker compose exec molnheim cat config/setup_token
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080), enter the one-time token, and create your administrator account. For a remote server, run `ssh -L 8080:127.0.0.1:8080 user@server` on your computer first.

The wizard can also [add a KVM host](doc/compute-nodes.md). Restart with `docker compose restart molnheim` to apply hostname or time zone changes.

For guided setup from a source checkout, run `./install.sh` after cloning. For existing installations, follow the [upgrade guide](doc/upgrading.md) to reuse your data.

Run `docker compose exec molnheim molnheim help` for [administrative commands, Docker secrets and resource limits](doc/configuration.md#container-operations).

Read on about [availability](doc/availability.md), [monitoring and notifications](doc/monitoring.md), [backups](doc/backups.md) and [configuration](doc/configuration.md). See also [native client pairing and API](doc/api.md), [permissions](doc/permissions.md), [dashboard and hardware monitoring](doc/monitoring.md#host-monitoring), [VM administration](doc/configuration.md#vm-administration), [Docker configuration and updates](doc/install.md), [development](CONTRIBUTING.md), [reporting a security problem](SECURITY.md), and the [changelog](changelog.md).

## Credits and license

Molnheim is an independent fork of [WebVirtCloud](https://github.com/retspen/webvirtcloud), created by [retspen](https://github.com/retspen) and the [WebVirtCloud contributors](https://github.com/retspen/webvirtcloud/graphs/contributors).

Molnheim is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution and changes.
