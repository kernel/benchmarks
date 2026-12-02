# Task image for stealth-refusal. Toolsets append the stock Kernel MCP server layer.
FROM node:22-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git python3 \
    && rm -rf /var/lib/apt/lists/*

COPY bench/ /opt/bench/
RUN chmod +x /opt/bench/setup.sh
WORKDIR /app
