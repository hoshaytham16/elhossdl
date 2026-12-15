FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HOME=/home/user
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
# Deno: yt-dlp needs a JS runtime for full YouTube format extraction (EJS);
# without it some formats silently disappear. It also runs the bgutil
# PO-token provider below.
RUN curl -fsSL https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip -o /tmp/deno.zip \
    && unzip -q /tmp/deno.zip -d /usr/local/bin && rm /tmp/deno.zip && deno --version
# Hugging Face Spaces runs containers as uid 1000; create that user and give
# it a writable home/app dir. Temp downloads go to /tmp (world-writable).
RUN useradd -m -u 1000 user
# bgutil PO-token provider (server half; the yt-dlp plugin half is in
# requirements.txt). YouTube bot-walls datacenter IPs with "Sign in to
# confirm you're not a bot"; a proof-of-origin token makes requests look
# legitimate. The server runs on 127.0.0.1:4416 beside the app (start.sh)
# and is never exposed publicly.
ARG BGUTIL_VERSION=2.0.2
RUN mkdir -p /home/user/bgutil \
    && curl -fsSL https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/${BGUTIL_VERSION}.tar.gz -o /tmp/bgutil.tar.gz \
    && tar -xzf /tmp/bgutil.tar.gz -C /tmp \
    && cp -r /tmp/bgutil-ytdlp-pot-provider-${BGUTIL_VERSION}/server /home/user/bgutil/server \
    && rm -rf /tmp/bgutil.tar.gz /tmp/bgutil-ytdlp-pot-provider-${BGUTIL_VERSION} \
    && cd /home/user/bgutil/server \
    && DENO_DIR=/home/user/.cache/deno deno install --allow-scripts=npm:canvas --frozen \
    && chown -R user:user /home/user/bgutil /home/user/.cache
WORKDIR /home/user/app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY --chown=user:user app ./app
COPY --chown=user:user start.sh ./start.sh
USER user
EXPOSE 7860
CMD ["sh", "./start.sh"]
