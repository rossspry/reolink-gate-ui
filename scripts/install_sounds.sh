#!/usr/bin/env bash
set -euo pipefail
ASSETS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.."; pwd)/assets/sounds"
if [ ! -d "$ASSETS_DIR" ]; then
  echo "No assets/sounds folder found. Aborting."
  exit 1
fi
WIN_ASSETS="$(wslpath -w "$ASSETS_DIR")"
powershell.exe -NoProfile -Command "
  New-Item -ItemType Directory -Force -Path 'C:\Alarm' | Out-Null;
  Copy-Item -Force -Path '${WIN_ASSETS}\*' -Destination 'C:\Alarm';
  Write-Host 'Installed sounds to C:\Alarm';
"
