FROM python:3.13-slim

WORKDIR /code
ENV PYTHONUNBUFFERED=1

# Install packages first. Docker reuses this step until requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app app
COPY businesses businesses
COPY static static

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
