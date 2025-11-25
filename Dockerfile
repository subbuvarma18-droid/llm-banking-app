FROM python:3.11-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app code
COPY . .

# Port FastAPI will use
ENV PORT=8000

EXPOSE 8000

# Start the app (using your working main.py)
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
