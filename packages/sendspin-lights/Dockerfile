FROM python:3.13-slim AS base

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


# The tests run on every build: the final image copies the marker file this stage produces.
FROM base AS test
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY bridge.py .
COPY tests tests
RUN python -m pytest -q tests && touch /tests-passed


FROM base
COPY --from=test /tests-passed /tests-passed
COPY bridge.py .

# Pairing identity and approvals live in /state. Keep it on a volume: a new identity has to
# be approved in Music Assistant again.
ENV STATE_DIR=/state
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir /state && chown app /state
VOLUME /state
USER app

CMD ["python", "-u", "bridge.py"]
