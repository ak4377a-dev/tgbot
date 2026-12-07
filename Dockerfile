FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/data

ENV DB_PATH=/app/data/tg_search.db
CMD ["python", "bot.py"]
