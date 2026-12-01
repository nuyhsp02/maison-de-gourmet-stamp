FROM docker.io/library/ubuntu@sha256:73b999393d07f2bf65a40373778a44dc9a6d54ad7718d29247d8ff9413c4d6a8

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1
COPY bootstrap-ca.pem /opt/ci-inputs/bootstrap-ca.pem
COPY ubuntu.sources /etc/apt/sources.list.d/ubuntu.sources
COPY apt-pins.txt /opt/ci-inputs/apt-pins.txt
# The public CA bundle comes from a SHA-256-pinned Ubuntu package, not the host.
# Ubuntu's archive signatures and package checksums remain mandatory.
RUN printf 'Acquire::https::CaInfo "/opt/ci-inputs/bootstrap-ca.pem";\n' > /etc/apt/apt.conf.d/99ci-ca \
    && apt-get -o Acquire::Retries=0 -o APT::Update::Error-Mode=any update \
    && xargs apt-get -o Acquire::Retries=0 -y --no-install-recommends install < /opt/ci-inputs/apt-pins.txt \
    && rm /etc/apt/apt.conf.d/99ci-ca \
    && apt-get clean

COPY inputs.lock.json fingerprint.py sqlite3.c requirements-test.txt requirements-prod.txt /opt/ci-inputs/
COPY wheels/ /opt/ci-inputs/wheels/
RUN chmod -R a+rX /opt/ci-inputs \
    && cd /opt/ci-inputs \
    && python3 -c 'import hashlib,json,pathlib; p=pathlib.Path("sqlite3.c").read_bytes(); e=json.load(open("inputs.lock.json"))["sqlite"]; assert hashlib.sha256(p).hexdigest()==e["sha256"]; assert hashlib.sha3_256(p).hexdigest()==e["sha3_256"]' \
    && mkdir -p /opt/maison-prod/sqlite-lib \
    && gcc -O2 -fPIC -shared -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_FTS5 sqlite3.c -o /opt/maison-prod/sqlite-lib/libsqlite3.so.0 -lm -lpthread -ldl \
    && python3 -m venv /opt/test/.venv \
    && python3 -m venv /opt/maison-prod/.venv \
    && /opt/test/.venv/bin/python -m pip install --disable-pip-version-check --no-index --find-links=/opt/ci-inputs/wheels --only-binary=:all: --require-hashes -r requirements-test.txt \
    && /opt/maison-prod/.venv/bin/python -m pip install --disable-pip-version-check --no-index --find-links=/opt/ci-inputs/wheels --only-binary=:all: --require-hashes -r requirements-prod.txt \
    && /opt/test/.venv/bin/python -m pip check \
    && /opt/maison-prod/.venv/bin/python -m pip check

ENV PATH=/opt/test/.venv/bin:$PATH LD_LIBRARY_PATH=/opt/maison-prod/sqlite-lib
