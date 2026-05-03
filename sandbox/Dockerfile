# Sandbox image for the Autonomous PR system.
# Runs Claude Code against a mounted bare repo, executes pytest, and writes
# a structured result + unified diff to /out.

FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NODE_MAJOR=20

# System dependencies: git for worktrees, curl for the Node setup script,
# jq for shell-side JSON sanity checks, tini for clean signal handling.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
        tini \
 && curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && apt-get purge -y --auto-remove \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

# Pytest is needed at the system level so the entrypoint can invoke it
# regardless of whether the target repo pins a version in requirements.txt.
RUN pip install --no-cache-dir "pytest>=8.0"

# Claude Code SDK / CLI.
RUN npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force

# Sandbox layout:
#   /repo  - bare clone of the target repository (mounted, read/write)
#   /in    - input directory containing scoped_prompt.json (mounted, ro)
#   /out   - output directory for result.json + diff.patch (mounted)
#   /work  - ephemeral worktree created at runtime, never persisted
RUN mkdir -p /repo /in /out /work

VOLUME ["/repo", "/in", "/out"]

WORKDIR /work

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
# Shared deterministic demo fixer — single source of truth used by both the
# orchestrator's --local-sandbox path and this image's entrypoint. The file
# is staged into the build context by sandbox/build.sh.
COPY demo_fixer.py /usr/local/bin/demo_fixer.py
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/demo_fixer.py

# tini reaps zombies and forwards signals so timeouts/cancellations propagate
# cleanly to claude and pytest child processes.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
