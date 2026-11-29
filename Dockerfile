# Production Dockerfile for SOGo 6 Server
# Multi-stage build: builder → production

# ---- Builder Stage ----
FROM python:3.11-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libldap2-dev \
    libsasl2-dev \
    libxml2-dev \
    libxmlsec1-dev \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=off

# Install pip packages in one layer (uses pyproject.toml for deps)
COPY pyproject.toml ./

# Install all runtime dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir \
        flask flask-compress flask-cors flask-smorest \
        gunicorn celery \
        prometheus-client authlib pyotp qrcode[pil] webauthn \
        marshmallow icalendar \
        psycopg[binary] mysql-connector-python python-ldap redis \
        cryptography pyjwt pydantic pydantic-settings \
        sievelib yarl debugpy pysaml2 pytz \
    && rm -rf /root/.cache/pip

# Copy source
COPY . .

# ---- Production Stage ----
FROM python:3.11-slim

WORKDIR /app

# Install runtime system dependencies only
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libpq5 \
    libldap2 \
    libsasl2-2 \
    xmlsec1 \
    libxml2 \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_ENV=production \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=off \
    SOGO_INIT_SYSTEM_SETTINGS_PATH=/app/scripts/init/system_settings.json \
    SOGO_INIT_DOMAIN_SETTINGS_PATH=/app/scripts/init/domain_settings.json

# Copy Python packages and app code from builder
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /build/app /app/app

# Ship the bootstrap init JSONs (system + default-domain settings) into the
# runtime image so a fresh install auto-initializes on first boot via
# check_basic_config()/init_sogo — without them every deployment parks in the
# S000001 "Sogo Has Not Been Configured Yet" state and the webmail login page
# reports "Unable to reach the server". The default-domain file carries a
# PostgreSQL users-table user source (no LDAP); ${VAR} placeholders are
# expanded from the environment at init time.
# (Re-added after the python:3.11 rewrite dropped it — 4a79647 → 67745b5.)
COPY --from=builder /build/scripts/init /app/scripts/init

# Create log directory and non-root user
RUN mkdir -p /var/log/sogo /var/lib/sogo6/uploads/tmp /var/lib/sogo6/uploads && \
    addgroup --system --gid 1001 sogo && \
    adduser --system --uid 1001 --ingroup sogo --home /app sogo && \
    chown -R sogo:sogo /app && \
    chown -R sogo:sogo /var/log/sogo && \
    chown -R sogo:sogo /var/lib/sogo6

USER sogo

EXPOSE 5000

# Health check — use 127.0.0.1 (not localhost, Alpine resolves ::1 IPv6)
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://127.0.0.1:5000/api/user/v1/health || exit 1

# Run with gunicorn in production
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--timeout", "120", \
     "--access-logfile", "-", "--error-logfile", "-", \
     "app.run:app"]
