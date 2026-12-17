# Image for the learned detector only: the other services do not need scikit-learn.
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt requirements-ml.txt ./
RUN pip install --no-cache-dir -r requirements-ml.txt

COPY services ./services
COPY ml ./ml

CMD ["uvicorn", "services.ml_detector.main:app", "--host", "0.0.0.0", "--port", "8000"]
