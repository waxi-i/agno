# Build context is the repository root: installs the agno source from this checkout
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY libs/agnoctl libs/agnoctl
COPY libs/agno libs/agno
RUN pip install --no-cache-dir ./libs/agnoctl "./libs/agno[os,sqlite,openai,mcp]"

# Node.js for dsh plugins (npm packages); git to search repositories outside GitHub
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=node:24-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:24-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && node --version && npm --version

# Packages your plugins need
COPY server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server/app app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7777"]
