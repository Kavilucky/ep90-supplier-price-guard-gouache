FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "psycopg[binary]>=3.2,<4" "openpyxl>=3.1,<4"
COPY prices.py worker.py catalog.csv ./
CMD ["python","-u","worker.py"]
