# Bot WhatsApp (Node + Baileys)
#
# Build:  docker build -t chatbot-lidia-bot .
FROM node:22-slim

ENV NODE_ENV=production \
    TZ=America/Sao_Paulo \
    PYTHON_API_URL=http://api:5000

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --omit=dev

COPY src ./src

# Sessão do WhatsApp (auth_info). Em Docker, monte um volume aqui:
#   volumes: ["./data/auth_info:/app/auth_info"]
RUN mkdir -p /app/auth_info

CMD ["node", "src/index.js"]
