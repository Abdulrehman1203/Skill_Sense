# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONPATH=/app \
    DJANGO_SETTINGS_MODULE=ai_interview_recruitment.container_settings
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libmagic1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 app && useradd --uid 10001 --gid app --create-home app
COPY deploy/containers/requirements-*.txt /app/deploy/containers/
COPY requirements-vision.txt /app/requirements-vision.txt

FROM base AS web
# The upload API needs OCR for name validation before handing the resume to Celery.
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr poppler-utils \
    && rm -rf /var/lib/apt/lists/*
RUN pip install -r deploy/containers/requirements-web.txt
COPY --chown=app:app manage.py /app/
COPY --chown=app:app ai_interview_recruitment /app/ai_interview_recruitment
COPY --chown=app:app interview_system /app/interview_system
COPY --chown=app:app ai /app/ai
COPY --chown=app:app templates /app/templates
COPY --chown=app:app deploy/containers/vision_start.py deploy/containers/import_check.py deploy/containers/smoke.py /app/deploy/containers/
RUN mkdir -p /app/staticfiles /app/media /app/state /app/model-cache && chown -R app:app /app
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "ai_interview_recruitment.socket_server", "-b", "0.0.0.0", "-p", "8000", "--access-log", "/dev/null", "ai_interview_recruitment.asgi:application"]

FROM web AS general-worker
USER root
RUN pip install torch==2.14.0 --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r deploy/containers/requirements-general.txt
USER 10001:10001
CMD ["python", "-m", "ai_interview_recruitment.general_worker"]

FROM web AS vision-worker
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install -r deploy/containers/requirements-vision.txt
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=2
USER 10001:10001
CMD ["python", "deploy/containers/vision_start.py"]

# Explicit staging/production targets inherit source/dependency boundaries only.
FROM web AS production-web
ENV DJANGO_SETTINGS_MODULE=ai_interview_recruitment.production_settings
FROM general-worker AS production-general-worker
ENV DJANGO_SETTINGS_MODULE=ai_interview_recruitment.production_settings
FROM vision-worker AS production-vision-worker
ENV DJANGO_SETTINGS_MODULE=ai_interview_recruitment.production_settings

FROM web AS replay-worker
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
USER 10001:10001
CMD ["celery", "-A", "ai_interview_recruitment", "worker", "-Q", "interview_replay", "--concurrency=1", "--prefetch-multiplier=1", "--max-tasks-per-child=10", "--loglevel=INFO", "--hostname=replay@%h"]

FROM replay-worker AS production-replay-worker
ENV DJANGO_SETTINGS_MODULE=ai_interview_recruitment.production_settings
