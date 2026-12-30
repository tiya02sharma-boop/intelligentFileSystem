# ---- Build stage ----
FROM gcc:12.5.0-bookworm AS builder

WORKDIR /build
COPY backend/ ./

RUN g++ -O2 -std=c++17 -o ifs \
    server.cpp bst.cpp linkedlist.cpp \
    && strip ifs

# ---- Runtime stage ----
FROM python:3.11-slim-bookworm

WORKDIR /app

# Install Tesseract OCR (optional for image OCR)
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*

# Copy compiled binary, frontend, and NLP service
COPY --from=builder /build/ifs ./backend/ifs
COPY frontend/ ./frontend/
COPY nlp/ ./nlp/
COPY start.sh ./start.sh
RUN chmod +x ./start.sh ./backend/ifs

RUN pip install --no-cache-dir -r ./nlp/requirements.txt

# Railway / Render inject $PORT at runtime
ENV PORT=8080
ENV IFS_NLP_PORT=8001

EXPOSE 8080

CMD ["./start.sh"]
