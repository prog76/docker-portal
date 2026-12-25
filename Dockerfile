ARG PYTHON_SLIM_BASE=python:3.12-slim@sha256:05cda9777409a9c3ffddd94a4c476b79f0769a0b4857f0c7ed9226b6800b0d6f
FROM ${PYTHON_SLIM_BASE}

# Bake in websockets so xterm terminal survives container recreation
RUN pip install --no-cache-dir websockets

COPY scout.py /app/scout.py
COPY portal_web.py portal_lifecycle.py web-endpoints.json /app/
COPY portal.html /app/portal.html
COPY static/ /app/static/

EXPOSE 9099 9100

CMD ["python3", "/app/scout.py"]
