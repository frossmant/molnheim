# The Molnheim website

Plain PHP 8.1 or newer: no framework, no build step, no database. It sets no cookies and loads nothing from other sites.

| | |
|---|---|
| `index.php`, `tour.php`, `install.php`, `changelog.php`, `404.php` | The pages |
| `inc/site.php` | The site's address, the link to the source, and the frame around every page |
| `assets/` | Styles, script, font and pictures |

The changelog and the version are read from `changelog.md` and `VERSION` one folder up. When you copy only this folder to a web host, put those two files in it, or the changelog page links to GitHub instead.

## Look at it

```sh
php -S 127.0.0.1:8200 -t public-web
```

## Run it

With Docker, from this folder:

```sh
docker compose up -d
```

It answers on `127.0.0.1:8090`. For another address or port set `MOLNHEIM_WEBSITE_PORT`, such as `0.0.0.0:8090`.

On any Apache or nginx with PHP, point the document root at this folder. Apache reads `.htaccess`. With nginx, add:

```nginx
index index.php;
error_page 404 /404.php;
location ~ ^/(inc/|README\.md|compose\.yaml|\.) { return 404; }
location / { try_files $uri $uri/ =404; }
```

## The address

`SITE_URL` in `inc/site.php` is `https://molnheim.kladhest.se/`. It is used for search engines and shared links only. The panel and the website cannot both answer at the root of the same host name: give one of them a name of its own and change its reverse proxy entry, and `SITE_URL` or the panel's `MOLNHEIM_HOSTNAME`.

## The pictures

They show a demo with invented organizations. Do not replace them with pictures of a real installation: they would tell its host names.
