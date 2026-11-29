FROM python:3.12-slim

# Bake in websockets so xterm terminal survives container recreation
RUN pip install --no-cache-dir websockets

COPY scout.py /app/scout.py
COPY portal.html /app/portal.html
COPY static/ /app/static/

EXPOSE 9099 9100

CMD ["python3", "/app/scout.py"]
