# One image per Python/FastAPI service: docker build --build-arg SERVICE=gateway .
# The style-agent has its own Dockerfile (it also bundles Node/ESLint/Prettier/Ruff/Black).
FROM python:3.12-slim AS base

ARG SERVICE
RUN test -n "$SERVICE" || (echo "Set --build-arg SERVICE=<service>" && exit 1)

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    SERVICE=${SERVICE}

WORKDIR /repo
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY python/packages ./python/packages
COPY docs/design/schema/schema.sql ./docs/design/schema/schema.sql
COPY services/${SERVICE} ./services/${SERVICE}

RUN addgroup --system app && adduser --system --ingroup app app \
    && chown -R app:app /repo

USER app
ENV PYTHONPATH=/repo/python/packages:/repo/services/${SERVICE}
CMD ["sh", "-c", "cd /repo/services/${SERVICE} && exec python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
