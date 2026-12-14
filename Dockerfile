FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl unzip git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Deno for yt-dlp's YouTube JavaScript challenge solving
RUN curl -fsSL https://deno.land/install.sh | sh

ENV DENO_INSTALL=/root/.deno
ENV PATH="/root/.deno/bin:${PATH}"

# Node.js 22+, needed to run the bgutil PO Token provider's HTTP server
# (https://github.com/Brainicism/bgutil-ytdlp-pot-provider). Without a PO
# token, YouTube's own anti-bot system increasingly refuses yt-dlp requests
# from datacenter IPs (Railway included) with "Requested format is not
# available" or "Sign in to confirm you're not a bot", even with valid
# cookies — this is the actual, currently-maintained fix for that, not a
# client-name workaround.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Build the PO Token provider's HTTP server at image-build time. It's run as
# a background sidecar process by entrypoint.sh, bound to 127.0.0.1:4416 —
# the default address the bgutil-ytdlp-pot-provider pip plugin (see
# requirements.txt) looks for with zero extra yt-dlp config.
RUN git clone --single-branch --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil-ytdlp-pot-provider \
    && cd /opt/bgutil-ytdlp-pot-provider/server \
    && npm ci \
    && npx tsc

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN chmod +x entrypoint.sh

CMD ["./entrypoint.sh"]
