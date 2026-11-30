FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
 && curl -fL --retry 3 https://mega.nz/linux/repo/Debian_12/amd64/megacmd-Debian_12_amd64.deb -o /tmp/megacmd.deb \
 && apt-get install -y /tmp/megacmd.deb \
 && rm -rf /var/lib/apt/lists/* /tmp/megacmd.deb
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
ENV PYTHONUNBUFFERED=1
CMD ["python", "bot.py"]
