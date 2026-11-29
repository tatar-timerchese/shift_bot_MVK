FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Устанавливаем зависимости первыми, чтобы кешировать слой при правках кода
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем весь код проекта
COPY . .

# По умолчанию запускаем бота (для API переопределим команду в docker-compose.yml)
CMD ["python", "main.py"]
