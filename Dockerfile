FROM python:3.13-slim-bookworm
ARG INSTALL_BLACKSMITH=0
# Installation is opt-in and must be pinned: provide a release URL and its
# SHA-256. There is no mutable default installer.
ARG BLACKSMITH_INSTALLER=
ARG BLACKSMITH_INSTALLER_SHA256=
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ROUTER_DB=/data/router.sqlite3 ROUTER_CONFIG=/etc/router/config.json BLACKSMITH_DISABLE_AUTO_UPDATE=1
WORKDIR /app
COPY runner_router.py ./
COPY router ./router
COPY --chown=10001:10001 docker/data/ /data/
# Optional target only: users without Blacksmith keep the minimal base image.
USER root
RUN if [ "$INSTALL_BLACKSMITH" = "1" ]; then \
      if [ -z "$BLACKSMITH_INSTALLER" ] || [ -z "$BLACKSMITH_INSTALLER_SHA256" ]; then \
        echo "INSTALL_BLACKSMITH=1 requires BLACKSMITH_INSTALLER and BLACKSMITH_INSTALLER_SHA256" >&2; \
        exit 2; \
      fi && \
      apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && \
      curl -fsSL "$BLACKSMITH_INSTALLER" -o /tmp/blacksmith-install && \
      echo "$BLACKSMITH_INSTALLER_SHA256  /tmp/blacksmith-install" | sha256sum -c - && \
      sh /tmp/blacksmith-install && \
      blacksmith --version && \
      rm -f /tmp/blacksmith-install && \
      apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*; \
    fi
USER 10001:10001
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["python", "-m", "router.service", "health"]
ENTRYPOINT ["python", "-m", "router.service"]
CMD ["serve"]
