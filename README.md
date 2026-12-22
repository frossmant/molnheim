<!-- Modified for Molnheim. -->
<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/brand/logo-dark.svg">
    <img alt="Molnheim" src="static/brand/logo.svg" width="420">
  </picture>
</h1>

Molnheim is a web interface for managing KVM hosts and virtual machines through libvirt. You can create VMs, open their consoles, manage storage and networks, and schedule backups from your browser.

**Molnheim only supports container deployments.** Run the panel with Docker Compose on Linux. The KVM hosts it manages can be separate machines.

## Deploy with Docker Compose

Install Git, Docker Engine with BuildKit, and Docker Compose v2.24 or newer. For a fresh installation, run the following on the Docker host.

```bash
git clone --branch codex/initial-cleanup https://github.com/frossmant/molnheim.git
cd molnheim
cp .env.example .env
chmod 600 .env
docker compose up -d --wait
docker compose exec molnheim cat data/setup_token
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080), enter the one-time token, and create your administrator account. For a remote server, run `ssh -L 8080:127.0.0.1:8080 user@server` on your computer first.

The wizard can also [add a KVM host](doc/compute-nodes.md). Restart with `docker compose restart molnheim` to apply hostname or time zone changes.

Prefer guided installation? Run `./install.sh --docker` from the checkout instead of copying the environment file and starting Compose yourself.

See [Docker configuration and updates](doc/install.md), [development](CONTRIBUTING.md), and the [changelog](changelog.md).

## Credits and license

Molnheim is an independent fork of [WebVirtCloud](https://github.com/retspen/webvirtcloud), created by [retspen](https://github.com/retspen) and the [WebVirtCloud contributors](https://github.com/retspen/webvirtcloud/graphs/contributors).

Molnheim is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution and changes.
