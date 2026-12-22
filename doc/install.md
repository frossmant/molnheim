<!-- Modified for Molnheim. -->
# Install Molnheim with Docker Compose

Molnheim only supports container deployments. Follow the [quick start](../README.md#deploy-with-docker-compose) for local access.

## Docker

The panel listens on port 80 and accepts requests for `localhost` by default. For remote access, create `docker-compose.override.yml` in the repository root. Replace the example hostname and IP address with those of your server.

```yaml
services:
  molnheim:
    environment:
      ALLOWED_HOSTS: localhost,molnheim.example.com,192.0.2.10
```

Run `docker compose up -d` to apply the settings. Docker volumes store the database, secret key, SSH keys, TLS certificates and [backups](backups.md). See [environment variables](configuration.md#environment-variables) for more options.

## First login

Once the container finishes starting, retrieve the generated password for `admin`.

```bash
docker compose exec molnheim cat data/admin_password
```

Open [http://localhost](http://localhost) or your configured server address. Sign in as `admin` and choose a new password. Molnheim then deletes the initial password file.
