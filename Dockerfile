FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /app/data
ENV DATA_DIR=/app/data
ENV PORT=8484

EXPOSE 8484

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8484"]
