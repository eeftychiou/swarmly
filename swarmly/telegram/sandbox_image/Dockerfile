# The image `sandbox.backend: docker` runs an agent's CLI in (docs/SANDBOX.md).
#
#   swarmly-telegram sandbox-build          (or, from a checkout:)
#   docker build -t swarmly-agent:latest swarmly/telegram/sandbox_image
#
# One image serves every agent; leave out a CLI with --build-arg INSTALL_<NAME>=0.
# The container's home (/home/agent) is a host folder mounted at run time, so nothing the
# CLIs keep there (logins, sessions) is baked into the image, and the CLIs themselves are
# installed outside it.
FROM node:22-bookworm-slim

ARG INSTALL_CLAUDE=1
ARG INSTALL_CODEX=1
ARG INSTALL_AGY=1
# DeepSeek Harness (dsh) is a developer preview with breaking changes expected, so the version
# is pinned (the one swarmly's dsh adapter was checked against). It adds about 1.3 GB of
# packages; leave it out with --build-arg INSTALL_DSH=0.
# It asks for Node 24.9; the node:22 base (22.18 or later) runs it (checked: 22.23.5).
ARG INSTALL_DSH=1
ARG DSH_VERSION=0.2.2-rc.5
# Reasonix (archived upstream 2026-11-12; use dsh above) has no npm package; pass the install command for your release, e.g.
#   --build-arg REASONIX_INSTALL="curl -fsSL https://.../install.sh | sh"
ARG REASONIX_INSTALL=""

# What agents reach for while developing: git and gh, a C toolchain for native npm and pip
# packages, Python with pip, venv and uv, and the usual archive and JSON tools. There is no sudo
# in the box (no-new-privileges), so add what a project needs here, by name:
#   --build-arg EXTRA_PACKAGES="postgresql-client golang"
ARG EXTRA_PACKAGES=""

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash build-essential ca-certificates curl file git gh jq less openssh-client \
      pkg-config procps python-is-python3 python3 python3-dev python3-pip python3-venv \
      ripgrep unzip util-linux wget xz-utils zip \
      $EXTRA_PACKAGES \
 && rm -rf /var/lib/apt/lists/*

# The image's user is `agent`, uid 1000 (the usual first user on a Linux host). On Linux
# the transport runs the container as your own uid:gid instead, so files are yours.
RUN usermod -l agent -d /home/agent -m node && groupmod -n agent node

# A checkout mounted from the host belongs to another uid as git sees it; inside this
# throwaway box every mounted folder is the agent's to work in.
RUN git config --system safe.directory '*' \
# A push from the agent's own turn signs in with its GH_TOKEN through gh, as the transport's
# git sync does. There are no SSH keys in the box, so GitHub SSH remotes go over HTTPS.
 && git config --system credential.https://github.com.helper '' \
 && git config --system --add credential.https://github.com.helper '!gh auth git-credential' \
 && git config --system url.https://github.com/.insteadOf git@github.com: \
 && git config --system --add url.https://github.com/.insteadOf ssh://git@github.com/

# uv, so a project with a uv.lock gets exactly its locked versions (devenv.py runs
# `uv sync --frozen` in each folder); without it the setup falls back to pip, whose versions
# can drift from the lock. The official image's static binaries, into /usr/local/bin.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

RUN if [ "$INSTALL_CLAUDE" = "1" ]; then npm install -g @anthropic-ai/claude-code; fi \
 && if [ "$INSTALL_CODEX" = "1" ]; then npm install -g @openai/codex; fi \
 && if [ "$INSTALL_DSH" = "1" ]; then npm install -g "@deepseek-ai/dsh@$DSH_VERSION"; fi \
 && npm cache clean --force

# Antigravity CLI: the official installer, into /opt/agy (the home is replaced at run time).
RUN if [ "$INSTALL_AGY" = "1" ]; then \
      mkdir -p /opt/agy \
      && HOME=/opt/agy bash -c 'curl -fsSL --compressed https://antigravity.google/cli/install.sh | bash' \
      && found="$(find /opt/agy -name agy -type f -perm -u+x | head -n 1)" \
      && test -n "$found" && ln -sf "$found" /usr/local/bin/agy \
      && chmod -R a+rX /opt/agy; \
    fi

RUN if [ -n "$REASONIX_INSTALL" ]; then sh -c "$REASONIX_INSTALL"; fi

# Updates come from rebuilding the image; a CLI cannot rewrite its own install as `agent`.
# SSH_CONNECTION: no browser in here, so agy uses its copy-and-paste Google sign-in.
# DSH_TELEMETRY_DISABLED: dsh sends no session telemetry from the box.
ENV DISABLE_AUTOUPDATER=1 \
    DSH_TELEMETRY_DISABLED=1 \
    HOME=/home/agent \
    SSH_CONNECTION="sandbox 0 sandbox 0"

# Global installs go to the agent's home, since the agent cannot write /usr: `npm install -g`
# into ~/.npm-global, `pip install` (no venv) into ~/.local. The box is throwaway, so pip
# may install outside a venv; the home is kept across containers like the logins.
ENV NPM_CONFIG_PREFIX=/home/agent/.npm-global \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PATH=/home/agent/.local/bin:/home/agent/.npm-global/bin:$PATH

USER agent
WORKDIR /home/agent
CMD ["sleep", "infinity"]
