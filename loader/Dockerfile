FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY load_trips.py queries.py ./

# Print log lines immediately instead of buffering them
ENV PYTHONUNBUFFERED=1

CMD ["python", "load_trips.py"]
