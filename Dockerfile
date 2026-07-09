FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

# Render/Railway/Fly.io injectent PORT automatiquement ; 8000 en local par défaut.
ENV PORT=8000
EXPOSE 8000

CMD ["python", "server.py"]
