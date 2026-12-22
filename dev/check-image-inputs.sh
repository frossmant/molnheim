#!/bin/sh
# Modified for Molnheim.
set -eu
grep -Eq '^FROM docker.io/library/ubuntu:.*@sha256:[0-9a-f]{64} AS base' Dockerfile
grep -q -- '--require-hashes -r conf/runtime.lock' Dockerfile
if grep -E '^RUN .*--mount=type=cache' Dockerfile; then exit 1; fi
grep -Fq "org.opencontainers.image.version=\"$(cat VERSION)\"" Dockerfile
