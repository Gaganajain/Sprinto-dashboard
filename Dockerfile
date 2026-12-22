FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY config config
COPY scraper scraper
COPY web web
# the results of the last eval run, for the Evals page
COPY evals/results.json evals/results.json
# seed.db is optional: the companies already checked, for a server's first start
COPY seed.d[b] ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "scraper.server"]
