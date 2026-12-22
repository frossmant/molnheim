#!/bin/sh
# Modified for Molnheim. Only stage files. Never execute values from .env.
set -eu
umask 077
fail() { echo "$*" >&2; exit 1; }
src=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
dest=./molnheim
archive=
while getopts d:i: opt; do
    case "$opt" in
        d) dest=$OPTARG ;;
        i) archive=$OPTARG ;;
        *) fail "Usage: sh install.sh [-d DIR] [-i FILE]" ;;
    esac
done
shift "$((OPTIND - 1))"
[ "$#" = 0 ] || fail "Unexpected argument"
if [ -z "$archive" ]; then
    for file in "$src"/images/*.tar "$src"/images/*.tar.gz; do
        [ -f "$file" ] || continue
        [ -z "$archive" ] || fail "Multiple images found. Select one with -i FILE."
        archive=$file
    done
fi
[ -s "$archive" ] || fail "Provide an image under images/ or use -i FILE."
name=${archive##*/}
case "$name" in
    *.tar.gz) tag=${name%.tar.gz} ;;
    *.tar) tag=${name%.tar} ;;
    *) fail "Expected a .tar or .tar.gz archive" ;;
esac
case "$tag" in
    molnheim-*) tag=${tag#molnheim-} ;;
    *) tag=latest ;;
esac
case "$tag" in ''|[.-]*|*[!A-Za-z0-9._-]*) fail "Invalid image tag" ;; esac
[ "${#tag}" -le 128 ] || fail "Image tag is too long"
mkdir -p "$dest"
dest=$(CDPATH= cd "$dest" && pwd -P)
[ "$dest" != / ] && [ "$dest" != "$src" ] || fail "Choose a dedicated installation directory"
mkdir -p "$dest/images"
for path in .env .env.previous images images/current docker-compose.yml update.sh env.example; do
    [ ! -L "$dest/$path" ] || fail "Unexpected symlink: $path"
done
stage=$(mktemp -d "$dest/.install.XXXXXX")
trap 'rm -rf "$stage"' EXIT
cp "$archive" "$stage/$name"
cp "$src/docker-compose.yml" "$src/update.sh" "$stage/"
cp "$src/.env.example" "$stage/env.example"
image=molnheim:$tag
if [ -f "$dest/.env" ]; then
    cp "$dest/.env" "$stage/.env.previous"
    chmod 600 "$stage/.env.previous"
    awk -v image="$image" '/^MOLNHEIM_IMAGE=/{if(!n++) print "MOLNHEIM_IMAGE="image; next} {print}
        END{if(!n) print "MOLNHEIM_IMAGE="image}' "$dest/.env" > "$stage/.env"
    awk -F= 'NR==FNR {seen[$1]=1;next} /^[A-Z_]+=/{if(!seen[$1]) print "New setting in env.example: "$1}' "$stage/.env" "$stage/env.example"
else
    hosts=$({
        echo localhost; echo 127.0.0.1
        hostname 2>/dev/null || :
        hostname -f 2>/dev/null || :
        ip -o -4 addr show 2>/dev/null | awk '$2 !~ /^(docker|br-|veth|virbr|podman|cni|lo$)/ && $3=="inet" {split($4,a,"/");print a[1]}'
    } | awk '/^[a-zA-Z0-9][a-zA-Z0-9.-]*$/ && !seen[$0]++ {print}' | paste -sd, -)
    origins=$(echo "$hosts" | awk -F, '{for(i=1;i<=NF;i++) printf "%shttps://%s:8443", (i==1?"":","),$i}')
    password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
    [ "${#password}" = 48 ] || fail "Password generation failed"
    sed -e "s|^MOLNHEIM_IMAGE=.*|MOLNHEIM_IMAGE=$image|" \
        -e "s|^MOLNHEIM_ADMIN_PASSWORD=.*|MOLNHEIM_ADMIN_PASSWORD=$password|" \
        -e "s|^MOLNHEIM_ALLOWED_HOSTS=.*|MOLNHEIM_ALLOWED_HOSTS=$hosts|" \
        -e "s|^MOLNHEIM_CSRF_TRUSTED_ORIGINS=.*|MOLNHEIM_CSRF_TRUSTED_ORIGINS=$origins|" \
        "$stage/env.example" > "$stage/.env"
fi
chmod 600 "$stage/.env"
mv "$stage/$name" "$dest/images/"
if [ -f "$stage/.env.previous" ]; then mv "$stage/.env.previous" "$dest/"; fi
for f in env.example docker-compose.yml update.sh .env; do mv "$stage/$f" "$dest/"; done
for file in "$dest"/images/molnheim-*.tar "$dest"/images/molnheim-*.tar.gz; do
    if [ -f "$file" ] && [ "$file" != "$dest/images/$name" ]; then rm -f "$file"; fi
done
printf '%s\n' "$name" > "$stage/current"
mv "$stage/current" "$dest/images/current"
if [ -n "${password:-}" ]; then printf 'Initial admin password: %s\n' "$password"; fi
printf 'Review %s/.env, then run sh update.sh in that directory.\n' "$dest"
