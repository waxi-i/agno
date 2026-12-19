# Build context is the repository root: installs the agno source from this checkout
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY libs/agnoctl libs/agnoctl
COPY libs/agno libs/agno
RUN pip install --no-cache-dir ./libs/agnoctl "./libs/agno[os,sqlite,openai,anthropic,mcp]"

# Packages your plugins need
COPY server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server/app app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7777"]
