FROM python:3.12-bookworm

# Node.js (for Claude Code CLI)
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && \
    apt-get install -y nodejs

# System packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-client git fzf jq vim nano less curl wget sudo tmux gosu \
    && rm -rf /var/lib/apt/lists/*

# Claude Code CLI — latest.
RUN npm install -g @anthropic-ai/claude-code@latest

# Create claude user
RUN groupadd -g 1000 claude && \
    useradd -m -u 1000 -g claude -s /bin/bash claude && \
    echo "claude ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/claude

# Python deps
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy code
COPY channelmaster/ ./channelmaster/
COPY toptic_mcp/ /opt/toptic-mcp/
COPY BRANDING VERSION /app/
COPY docker/entrypoint.sh /entrypoint.sh
# Sourced by the entrypoint, which looks for it next to itself.
COPY docker/extensions.sh /extensions.sh
RUN chmod +x /entrypoint.sh

# Create dirs. /run/channelmaster is the default Unix socket parent for
# channels-mode agents; /tmp/channelmaster-1000 is the rootless fallback.
# channel.py is copied as part of toptic_mcp/ above.
RUN mkdir -p /app/agents /app/logs /run/channelmaster /tmp/channelmaster-1000 && \
    chmod 700 /run/channelmaster /tmp/channelmaster-1000 && \
    chown -R claude:claude /app /opt/toptic-mcp /run/channelmaster /tmp/channelmaster-1000

# Build provenance, passed via --build-arg by build_docker_image in
# deploy/common.sh, so an image tells which commit and VERSION it was built
# from: `docker inspect <image> --format '{{ index .Config.Labels
# "org.opencontainers.image.revision" }}'`, or `cat /app/BUILD_INFO` inside
# the container where inspect isn't available. Kept last: the values change
# with every commit, and anything after them would be rebuilt every time.
ARG GIT_SHA=unknown
ARG GIT_SHORT_SHA=unknown
ARG VERSION=unknown
ARG BUILD_TIME=unknown
LABEL org.opencontainers.image.revision="${GIT_SHA}"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.created="${BUILD_TIME}"
LABEL org.opencontainers.image.source="tt-channelmaster"
LABEL org.opencontainers.image.title="toptic.ai channelmaster"
ENV BUILD_GIT_SHA="${GIT_SHA}"
ENV BUILD_VERSION="${VERSION}"
RUN printf 'GIT_SHA=%s\nGIT_SHORT_SHA=%s\nVERSION=%s\nBUILD_TIME=%s\n' \
    "${GIT_SHA}" "${GIT_SHORT_SHA}" "${VERSION}" "${BUILD_TIME}" \
    > /app/BUILD_INFO

ENTRYPOINT ["/entrypoint.sh"]
