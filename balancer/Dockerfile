# Образ балансировщика нагрузки.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Единственный порт, который публикуется на хост.
ENV PORT=8000
EXPOSE 8000

CMD ["python", "app.py"]
