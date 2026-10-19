FROM python:3.12-slim
RUN pip install --no-cache-dir numpy==2.1.3
WORKDIR /app
COPY engine_testcell.py .
CMD ["python", "-u", "engine_testcell.py"]
