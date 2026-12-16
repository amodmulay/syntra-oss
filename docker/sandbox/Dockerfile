# Sandbox image for running submitted tests. Built once; the factory never runs code
# outside it when FACTORY_SANDBOX=docker. Runs as the unprivileged "nobody" user.
FROM python:3.12-slim

RUN pip install --no-cache-dir "pytest==8.3.5" \
    && rm -rf /root/.cache

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 HOME=/tmp
USER 65534:65534
WORKDIR /work
