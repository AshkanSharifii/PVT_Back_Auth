FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    ffmpeg \
    ghostscript \
    openjdk-21-jre-headless \
    unzip \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && JAVA_BIN="$(readlink -f "$(command -v java)")" \
    && echo "JAVA_HOME=$(dirname "$(dirname "$JAVA_BIN")")" > /etc/profile.d/java_home.sh \
    && . /etc/profile.d/java_home.sh \
    && echo "$JAVA_HOME" > /etc/java_home

ENV JAVA_HOME=/usr/lib/jvm/default-java
# Overridden below once the real path is known; keep a sane default for PATH.
RUN export JAVA_HOME="$(cat /etc/java_home)" \
    && echo "JAVA_HOME=$JAVA_HOME" >> /etc/environment

COPY requirements.txt requirements-clinical.txt ./
RUN pip install --no-cache-dir -r requirements-clinical.txt

COPY . .

# Bake local PDF/A assets (fonts/ICC/veraPDF) when network is available at build time.
RUN export JAVA_HOME="$(cat /etc/java_home)" \
    && export PATH="$JAVA_HOME/bin:$PATH" \
    && python scripts/bootstrap_pdfa_tools.py \
    || echo "PDF/A bootstrap skipped (run scripts/bootstrap_pdfa_tools.py at runtime if needed)"

ENV PATH="/usr/lib/jvm/default-java/bin:${PATH}"

EXPOSE 8000

CMD ["sh", "-c", "export JAVA_HOME=\"$(cat /etc/java_home 2>/dev/null || echo /usr/lib/jvm/default-java)\"; export PATH=\"$JAVA_HOME/bin:$PATH\"; exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
