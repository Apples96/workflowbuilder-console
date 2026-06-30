FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    DOCKER=1 \
    PIP_NO_CACHE_DIR=1 \
    DJANGO_SETTINGS_MODULE=main.settings

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        postgresql-client \
        libpq-dev \
        && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home --shell /bin/bash app

WORKDIR /code

# Install workflow_package deps first so a workflow-only edit doesn't bust
# the system-deps layer above.
COPY workflow_package/requirements.txt /code/workflow_package/requirements.txt
COPY requirements.txt /code/requirements.txt
RUN pip install -U pip setuptools wheel \
    && pip install -r /code/requirements.txt \
    && pip install -r /code/workflow_package/requirements.txt

COPY . /code

RUN chmod +x start.sh start-worker.sh bootstrap.sh validate-env.sh \
    && mkdir -p /code/static /code/media \
    && chown -R app:app /code

USER app

EXPOSE 8000

CMD ["./start.sh", "gunicorn", "--config", "gunicorn.conf.py", "main.wsgi:application"]
