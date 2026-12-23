FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir .

RUN useradd -m appuser \
 && mkdir /data \
 && chown appuser /data
USER appuser

VOLUME ["/data"]

EXPOSE 55555
EXPOSE 8080

CMD ["python", "-m", "tcpmesh"]
