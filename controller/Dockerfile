FROM python:3.11-slim

# Do not write .pyc files; flush logs immediately.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Patch what the base image shipped with: OS packages, plus the packaging tools whose
# bundled copies of jaraco.context and wheel were flagged by Trivy.
RUN apt-get update \
    && apt-get -y upgrade \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --upgrade pip setuptools wheel

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY decision.py ipa_controller.py ./

# Run as an unprivileged user (numeric UID so Kubernetes runAsNonRoot can verify it).
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ipa
USER 10001

CMD ["kopf", "run", "--standalone", "--all-namespaces", "ipa_controller.py"]
