FROM python:3.11-slim AS chat-face
COPY scripts/fetch_chat_face_assets.py /fetch.py
RUN python /fetch.py /face-assets

# A separate interpreter keeps vision dependencies out of the Django process.
FROM python:3.11-slim AS wrapped-vision
COPY requirements-wrapped.lock /tmp/
# The upstream Linux vision wheel is x86-64 only. Other architectures leave
# new captures disabled and can still serve existing videos.
RUN mkdir /opt/wrapped && if [ "$(uname -m)" = x86_64 ]; then \
      python -m venv /opt/wrapped && /opt/wrapped/bin/pip install --only-binary=:all: \
      --no-cache-dir --no-deps --require-hashes -r /tmp/requirements-wrapped.lock; fi
COPY --from=chat-face /face-assets/face_landmarker.task /opt/wrapped/
COPY scripts/fetch_wrapped_model.py /fetch_wrapped.py
RUN if [ -x /opt/wrapped/bin/python ]; then python /fetch_wrapped.py; fi

FROM python:3.11-slim AS dependencies

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-engine.txt requirements.lock ./
RUN pip install --no-cache-dir --prefix=/install --require-hashes -r requirements.lock

FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=dependencies /install /usr/local

# Only the Jobs worker launches browsers. Installing Chromium here, before any
# application code is copied, keeps the layer cached across code-only releases
# (playwright is hash-pinned in requirements.lock, so it changes only with it).
FROM base AS browsers
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN python -m playwright install --with-deps chromium

FROM base AS application

RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libegl1 libgles2 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=wrapped-vision /opt/wrapped /opt/wrapped
RUN if [ -x /opt/wrapped/bin/python ]; then MPLBACKEND=Agg MPLCONFIGDIR=/opt/wrapped/mpl \
      /opt/wrapped/bin/python -I -c "import cv2, mediapipe as mp; cv2.FaceRecognizerSF.create('/opt/wrapped/sface.onnx', ''); mp.tasks.vision.FaceLandmarker.create_from_model_path('/opt/wrapped/face_landmarker.task').close()"; fi

COPY . /app/
COPY --from=chat-face /face-assets /app/community_chat/static/chat-face/v1/vendor

# Collect static files with the same storage backend used at runtime. The
# build-only flag avoids loading production secrets while still creating the
# hashed manifest that Django Admin and DRF expect.
RUN DJANGO_STATIC_BUILD=True python manage.py collectstatic --noinput \
    && python -c "import json; manifest = json.load(open('/app/staticfiles/staticfiles.json')); paths = manifest.get('paths', {}); required = {'admin/css/base.css', 'rest_framework/css/bootstrap.min.css'}; missing = sorted(required - paths.keys()); assert not missing, f'Missing production static manifest entries: {missing}'"

EXPOSE 8000

CMD ["sh", "/app/scripts/start-web.sh"]

# The Jobs worker is the application image plus the cached browser layer.
# Other services reuse the common image.
FROM browsers AS jobs
COPY --from=application /app /app
EXPOSE 8000
CMD ["sh", "/app/scripts/start-web.sh"]

# Package CPU transcription and the multilingual base model only in the media worker.
FROM python:3.11-slim AS mentor-transcription
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends cmake g++ make curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL --retry 3 https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/4979e04f5dcaccb36057e059bbaed8a2f5288315 -o source.tgz \
    && echo "ec8e33f4c838ed459ad0a23da255c0262f150a6f54839a17e504ddf1495305d5  source.tgz" | sha256sum -c - \
    && tar -xzf source.tgz --strip-components=1 \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DBUILD_SHARED_LIBS=OFF -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build build --target whisper-cli -j2
RUN curl -fsSL --retry 3 https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-base.bin -o base.bin \
    && echo "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe  base.bin" | sha256sum -c -

# Only the dedicated introduction worker decodes untrusted files.
FROM base AS mentor-media
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=application /app /app
COPY --from=mentor-transcription /build/build/bin/whisper-cli /usr/local/bin/
COPY --from=mentor-transcription /build/base.bin /opt/whisper/base.bin
COPY --from=mentor-transcription /build/LICENSE /opt/whisper/whisper.cpp-LICENSE
COPY --from=mentor-transcription /build/tests/librispeech/normalizers/LICENSE /opt/whisper/whisper-model-LICENSE
CMD ["python", "manage.py", "process_mentor_introductions"]

# Keep an ordinary `docker build .` lean too.
FROM application AS runtime
