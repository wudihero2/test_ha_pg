FROM python:3.13-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -r -u 10001 -m console
COPY app ./app
ENV PYTHONUNBUFFERED=1 PITR_DATA_DIR=/var/lib/pitr-console
RUN mkdir -p /var/lib/pitr-console && chown console /var/lib/pitr-console
USER console
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"
CMD ["python", "-m", "app", "serve"]
