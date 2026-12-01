FROM python:3.11-slim

# ffmpeg for mp4 (deterministic testsrc) and mp3 (libmp3lame).
# libgl1/libglib2.0-0 are opencv-python-headless runtime deps.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
      numpy==1.26.4 \
      Pillow==10.3.0 \
      openpyxl==3.1.2 \
      opencv-python-headless==4.9.0.80

# OpenCV ships its own EXR codec but gates it behind this flag.
ENV OPENCV_IO_ENABLE_OPENEXR=1

WORKDIR /app
COPY generate.py /app/generate.py

# The worker's upload sidecar collects whatever lands in /data/output.
RUN mkdir -p /data/output

ENTRYPOINT ["python", "/app/generate.py"]
