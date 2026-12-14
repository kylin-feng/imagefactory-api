FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8878

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY imagefactory ./imagefactory
COPY server.py schema.sql ./

RUN groupadd --system app \
    && useradd --system --gid app --no-create-home app \
    && mkdir -p /data/images \
    && chown -R app:app /data /app

USER app

EXPOSE 8878
VOLUME ["/data/images"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8878/api/health', timeout=3); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "server.py"]