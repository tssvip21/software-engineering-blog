FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --only-upgrade --no-install-recommends \
        libpam-modules libpam-modules-bin libpam-runtime libpam0g zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock requirements-deploy.txt ./
RUN python -m pip install -r requirements-deploy.txt \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && useradd --uid 10001 --create-home petnote
COPY manage.py ./
COPY config/ config/
COPY care/ care/
COPY templates/ templates/
COPY static/ static/
COPY deploy/docker/entrypoint.sh deploy/docker/entrypoint-demo.sh deploy/docker/start-local.sh deploy/docker/serve.py deploy/docker/healthcheck.py deploy/docker/init-db.py deploy/docker/
COPY deploy/__init__.py deploy/source_files.py deploy/
RUN mkdir -p /app/data /app/staticfiles && chown -R petnote:petnote /app
USER petnote
EXPOSE 8000
ENTRYPOINT ["sh", "/app/deploy/docker/entrypoint.sh"]
CMD ["python", "/app/deploy/docker/serve.py"]
