# Сайт ТЗ-Аудитора для хостинга (Render, Hugging Face Spaces и др.).
# Ключ модели не кладётся в образ: его задают в настройках хостинга (GEMINI_API_KEY).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PUBLIC=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Хостинг сам передаёт порт в переменной PORT; по умолчанию 8000.
EXPOSE 8000
CMD ["python", "-m", "tz_auditor.web", "--public", "--no-browser"]
