# Monolit do porównań (scenariusze A/A+). Budowanie: docker build -f backend/monolith/Dockerfile backend
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Ten sam kod co mikroserwisy: routery Core API + logika rezerwacji workera.
COPY shared ./shared
COPY core_api ./core_api
COPY worker ./worker
COPY monolith ./monolith
COPY scripts ./scripts

EXPOSE 8000
CMD ["uvicorn", "monolith.main:app", "--host", "0.0.0.0", "--port", "8000"]
