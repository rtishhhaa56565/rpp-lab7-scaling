# Образ сервиса: один образ – три экземпляра (service-1/2/3) в docker-compose.
FROM python:3.12-slim

# Не создавать .pyc и сразу писать логи (print/logging) в вывод контейнера.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Сначала только зависимости: этот слой кэшируется и не пересобирается,
# если меняется лишь код приложения.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

# Порт внутри сети Docker; наружу он НЕ публикуется (доступ только через балансировщик).
ENV PORT=5000
EXPOSE 5000

CMD ["python", "app.py"]
