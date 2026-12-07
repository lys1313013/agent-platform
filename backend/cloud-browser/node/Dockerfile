FROM python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY node/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY node/app.py node/egress.py node/profile_store.py worker/chromium-seccomp.json ./
CMD ["python", "/app/app.py"]
