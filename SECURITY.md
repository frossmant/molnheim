# Security

Molnheim holds the keys to your KVM hosts, so please report a weakness privately and not in a public issue.

## Report a problem

Use **[Report a vulnerability](https://github.com/frossmant/molnheim/security/advisories/new)** on the repository's Security page. Only the maintainers see it.

Tell what an attacker needs, what they can then do, the steps that show it, and the version: `docker compose exec molnheim molnheim version`. Leave out real passwords, keys, addresses and names of your hosts.

If you believe your own panel was broken into, take it off the network first. Then replace its SSH key on every host, and the passwords of BMCs, mail and notification targets.

## Versions

Fixes go into the newest version. [Updating](doc/upgrading.md) tells how to get it.

## Running it safely

- Put the panel [behind HTTPS](doc/configuration.md#https-and-reverse-proxy) before others use it, and do not open it to the internet without need.
- Turn on two-factor sign-in or passkeys for administrators.
- Keep [panel backups](doc/backups.md#panel-backups) as safe as the hosts: they hold the keys to all of them.
- Give users [only the rights they need](doc/permissions.md).
