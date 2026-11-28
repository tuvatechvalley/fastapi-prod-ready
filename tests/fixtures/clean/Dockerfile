FROM python:3.12-slim
RUN adduser --system appuser
WORKDIR /app
COPY . .
USER appuser
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
