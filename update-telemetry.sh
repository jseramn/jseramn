#!/bin/bash
# Publish only derived profile assets; the private export stays on this machine.
set -euo pipefail
cd "$(dirname "$0")"
python scripts/publish_telemetry.py "$@"
