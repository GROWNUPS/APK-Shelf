FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends python3 aapt \
    && rm -rf /var/lib/apt/lists/*
COPY sorter.py /app/sorter.py
CMD ["python3", "-u", "/app/sorter.py"]
