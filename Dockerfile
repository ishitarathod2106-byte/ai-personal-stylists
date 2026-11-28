# Use a lightweight Python Linux environment
FROM python:3.10-slim

# Set the working directory inside the server
WORKDIR /app

# Keep the image small and make Python logs appear immediately in host logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Copy the requirements file and install the libraries
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy all your website files into the server
COPY . .

# Create the uploads folder so it doesn't crash when saving images
RUN mkdir -p static/uploads

# Render provides PORT at runtime; 7860 keeps the image compatible with
# Hugging Face Spaces when PORT is not set.
EXPOSE 7860

# Start the application using Gunicorn
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT:-7860} --workers 1 --threads 4 --timeout 120 app:app"]
