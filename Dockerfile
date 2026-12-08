FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./backend/
COPY frontend/ ./frontend/

# Render задаёт PORT сам (по умолчанию 10000), локально остаётся 8000.
ENV PORT=8000
EXPOSE 8000

# Один воркер: состояние (заявки, планы, трекер) живёт в памяти процесса.
CMD uvicorn backend.main:app --host 0.0.0.0 --port ${PORT}
