FROM python:3.12-slim-trixie AS ocr
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl cmake g++ make pkg-config libleptonica-dev
RUN curl -fsSL --retry 3 https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.5.5.tar.gz -o tess.tar.gz \
    && echo "b02cf6f37cfc95be5bf7e4b2d39e51997b1ac41f7beb4e2bd16777bb67561c79  tess.tar.gz" | sha256sum -c - \
    && tar xzf tess.tar.gz --strip-components=1 \
    && cmake -S . -B out -DCMAKE_INSTALL_LIBDIR=lib -DCMAKE_BUILD_TYPE=Release -DBUILD_TRAINING_TOOLS=OFF \
        -DBUILD_TESTS=OFF -DBUILD_SHARED_LIBS=ON -DDISABLE_ARCHIVE=ON -DDISABLE_CURL=ON \
    && cmake --build out --parallel 2 && cmake --install out --prefix /opt/ocr

FROM python:3.12-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    API_HOST=0.0.0.0 PORT=8000 OMP_THREAD_LIMIT=1 \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata
RUN apt-get update && apt-get install -y --no-install-recommends \
    libleptonica6 libgomp1 libstdc++6 tesseract-ocr-eng ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ocr /opt/ocr/bin/tesseract /usr/local/bin/
COPY --from=ocr /opt/ocr/lib/libtesseract.so* /usr/local/lib/
RUN ldconfig && tesseract --version | grep -Fx 'tesseract 5.5.5' \
    && tesseract --list-langs | grep -Fx eng
WORKDIR /app
COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY alembic ./alembic
RUN pip install . && python -c "import pymupdf; assert pymupdf.VersionBind == '2.2'" \
    && groupadd --system appuser && useradd --system --gid appuser --create-home appuser
USER appuser
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn app.main:app --no-proxy-headers --no-access-log --host ${API_HOST:-0.0.0.0} --port ${PORT:-8000}"]
