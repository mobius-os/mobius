#!/usr/bin/env bash
# `docker pull` that survives a passing registry or network failure.
#
#   scripts/docker-pull.sh [docker pull args...]
#
# A required check that pulls an image must not fail a change because one
# connection was reset. Every failure is tried again, since Docker reports a
# reset and a missing image alike; one that outlasts the waits still fails.
set -u

for wait in ${MOBIUS_DOCKER_PULL_WAITS-5 20 60}; do
  docker pull "$@" && exit 0
  echo "docker pull failed; trying again in ${wait}s" >&2
  sleep "$wait"
done
exec docker pull "$@"
