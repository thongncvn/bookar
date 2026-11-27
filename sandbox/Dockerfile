# Where the convert step's code runs: no network, no credentials, only the book's directory mounted at /work.
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils unzip file \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pymupdf beautifulsoup4 lxml
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1
WORKDIR /work
