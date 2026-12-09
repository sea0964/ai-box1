#!/usr/bin/env bash
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != "true" || "${RUNNER_OS:-}" != "Linux" || "${ImageOS:-}" != "ubuntu24" || "${RUNNER_ENVIRONMENT:-}" != "github-hosted" ]]; then
  echo "Refusing to clean disk outside the GitHub-hosted ubuntu-24.04 Linux runner." >&2
  exit 64
fi

readonly MINIMUM_AVAILABLE_KIB=$((20 * 1024 * 1024))

echo "Root filesystem before runner cleanup:"
df -Pk /

sudo rm -rf -- \
  /usr/local/lib/android \
  /usr/share/dotnet \
  /usr/local/.ghcup \
  /opt/hostedtoolcache/CodeQL

echo "Root filesystem after runner cleanup:"
df -Pk /

available_kib="$(df -Pk / | awk 'NR == 2 { print $4 }')"
if [[ ! "${available_kib}" =~ ^[0-9]+$ ]]; then
  echo "Unable to determine available root filesystem space." >&2
  exit 1
fi

if (( available_kib < MINIMUM_AVAILABLE_KIB )); then
  echo "Insufficient root filesystem space after runner cleanup: ${available_kib} KiB available; ${MINIMUM_AVAILABLE_KIB} KiB required." >&2
  exit 1
fi

echo "Runner disk preparation complete: ${available_kib} KiB available."
