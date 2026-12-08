FROM python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ROUTER_DB=/data/router.sqlite3 ROUTER_CONFIG=/etc/router/config.json
WORKDIR /app
COPY runner_router.py ./
COPY router ./router
COPY --chown=10001:10001 docker/data/ /data/
USER 10001:10001
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["python", "-m", "router.service", "health"]
ENTRYPOINT ["python", "-m", "router.service"]
CMD ["serve"]
