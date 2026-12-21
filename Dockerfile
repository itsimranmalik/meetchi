FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/itsimranmalik/meetchi"
LABEL org.opencontainers.image.description="Meetchi data recovery CLI & verification toolkit"

WORKDIR /app
COPY pyproject.toml README.md meetchi.py ./
COPY meetchi_pkg ./meetchi_pkg

RUN pip install --no-cache-dir ".[full]"

ENTRYPOINT ["meetchi"]
CMD ["--help"]
