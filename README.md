<!-- Modified for Molnheim. -->
<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/brand/logo-dark.svg">
    <img alt="Molnheim" src="static/brand/logo.svg" width="420">
  </picture>
</h1>

Molnheim is a web interface for managing KVM hosts and virtual machines through libvirt. You can create VMs, open their consoles, manage storage and networks, and schedule backups from your browser.

## Deploy with Docker Compose

Molnheim only supports container deployments. On a Linux host with Git, Docker Engine and Docker Compose installed, run the following commands.

```bash
git clone https://github.com/frossmant/molnheim.git
cd molnheim
docker compose up -d
```

Open [http://localhost](http://localhost) on the Docker host. For remote access, [configure the server hostname or IP address](doc/install.md#docker).

[Sign in as an administrator](doc/install.md#first-login) and [connect your first KVM host](doc/compute-nodes.md).

## Credits and license

Molnheim is an independent fork of [WebVirtCloud](https://github.com/retspen/webvirtcloud), created by [retspen](https://github.com/retspen) and the [WebVirtCloud contributors](https://github.com/retspen/webvirtcloud/graphs/contributors).

Molnheim is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution and changes.
