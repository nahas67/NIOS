# NIOS Core -- pure headless backend image (v4.8.3-V2.8).
#
# There is no UI build stage and no JavaScript runtime: the React cockpit was
# removed in V2.8 and Ring 3 now serves JSON + SSE only
# (ring3_cockpit/gateway/).
#
# Build:  docker build -f docker/Dockerfile -t nios-core:4.8.3 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV NIOS_DATA_DIR=/var/lib/nios
ENV PYTHONPATH=/app

WORKDIR /app

# Runtime dependencies first, alone, so an application-only change reuses the
# pip layer.  Every pin comes from requirements.lock.txt; there is no ad-hoc
# "install and hope" list in this file.
COPY requirements.lock.txt ./requirements.lock.txt
RUN pip install --no-cache-dir -r requirements.lock.txt

# Non-root runtime identity.  /var/lib/nios is the one writable state root
# (durable journal, IBOR sqlite, alerts, operator credential) and is mounted as
# a volume by compose; the rest of the filesystem may stay read-only.
RUN groupadd --gid 10001 nios \
    && useradd --uid 10001 --gid nios --no-create-home --shell /usr/sbin/nologin nios \
    && mkdir -p /var/lib/nios \
    && chown -R nios:nios /var/lib/nios

# Production backend code only.  tests/, data/, specs/ and .git/ are excluded
# both here and in .dockerignore.
COPY --chown=nios:nios core/ ./core/
COPY --chown=nios:nios ring0_vault/ ./ring0_vault/
COPY --chown=nios:nios ring1_spinal/ ./ring1_spinal/
COPY --chown=nios:nios ring2_brain/ ./ring2_brain/
COPY --chown=nios:nios ring3_cockpit/ ./ring3_cockpit/
COPY --chown=nios:nios scripts/ ./scripts/
COPY --chown=nios:nios NIOS_Core_architecture.json ./
COPY --chown=nios:nios pyproject.toml ./
COPY --chown=nios:nios README.md ./
COPY --chown=nios:nios RUNBOOK.md ./

USER nios

EXPOSE 8001

# A degraded gateway answers 503.  urlopen raises on any non-2xx, so the probe
# fails exactly when the control plane reports itself unhealthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8001/api/v2/cockpit/health', timeout=4); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "scripts/run_nios.py", "--port", "8001"]
