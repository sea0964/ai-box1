FROM python:3.12-slim@sha256:09f7da3bc104798d0afb40bc08d23ab2da20a76130cec1f2ef170848f5d85217

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

ARG AI_BOX_GATEWAY_INSTALL_TARGET=.

COPY pyproject.toml constraints.txt ./
COPY app ./app
COPY alembic.ini ./
COPY alembic ./alembic

RUN python -m pip install --no-cache-dir --upgrade pip==26.2.1 \
    && pip install --no-cache-dir --constraint constraints.txt "${AI_BOX_GATEWAY_INSTALL_TARGET}" \
    && python -m pip uninstall --yes pip \
    && useradd --create-home --uid 10001 aibox \
    && install -d -o aibox -g aibox -m 0750 /var/lib/aibox/originals

ARG AI_BOX_SOURCE_COMMIT_SHA=unknown
LABEL org.opencontainers.image.revision=${AI_BOX_SOURCE_COMMIT_SHA}

USER aibox

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
