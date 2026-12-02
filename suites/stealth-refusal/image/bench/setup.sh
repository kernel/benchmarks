#!/bin/bash
set -euo pipefail

# Pre-seed Pi's model catalog so Harbor's pinned Pi 0.85.1 can run latest
# Anthropic 5.5/5.2 and GPT-6.x models alongside Claude Code and Codex.
mkdir -p /tmp/harbor-pi-agent
chmod 700 /tmp/harbor-pi-agent
cp /opt/bench/pi-models.json /tmp/harbor-pi-agent/models.json
chmod 600 /tmp/harbor-pi-agent/models.json
