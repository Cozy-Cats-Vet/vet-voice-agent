# Viability test for Clef-flash. Build context is the repo root (see docker-compose.yml).
FROM python:3.13-slim
RUN pip install --no-cache-dir "pyyaml>=6" "pydantic>=2.6"
WORKDIR /app
COPY src/vetagent /app/src/vetagent
COPY config/script.yaml /app/config/script.yaml
COPY bench/clef/bench.py bench/clef/viability.py bench/clef/cases.jsonl /app/bench/clef/
ENTRYPOINT ["python", "-u", "/app/bench/clef/viability.py"]
