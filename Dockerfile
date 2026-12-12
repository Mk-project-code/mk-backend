# Runtime image for mk-backend (FastAPI/uvicorn). pyodbc (Azure SQL driver,
# see requirements.txt) needs Microsoft's ODBC Driver 18 for SQL Server
# installed at the OS level, plus unixodbc-dev's headers to build against -
# unlike psycopg2-binary before it, there's no self-contained wheel that
# bundles this. python:3.12-slim currently resolves to Debian 13 (trixie),
# NOT bookworm (12) - confirmed live (`docker run python:3.12-slim cat
# /etc/os-release`), since this tag floats to whatever Debian release
# python.org's image builders are currently basing it on. Using Microsoft's
# official packages-microsoft-prod.deb bootstrap (rather than manually
# curling the key + prod.list, which failed here: Debian 13's prod.list
# pins its repo to a specific /usr/share/keyrings/... signed-by path that a
# hand-rolled `gpg --dearmor -o /etc/apt/trusted.gpg.d/...` doesn't match)
# sidesteps needing to track that path/keyring convention per distro
# release ourselves. mk-scraper's Ubuntu-based image needs a different feed
# path (ubuntu/22.04, not debian/13) - see its own Dockerfile.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates \
    && curl -sSL -O https://packages.microsoft.com/config/debian/13/packages-microsoft-prod.deb \
    && dpkg -i packages-microsoft-prod.deb \
    && rm packages-microsoft-prod.deb \
    && apt-get update \
    # libgssapi-krb5-2 is only a Recommends of msodbcsql18, not a Depends,
    # so --no-install-recommends silently drops it - confirmed live: the
    # driver .so loads via dlopen() at connect time (not at apt-install
    # time), so this doesn't fail the build, only every real connection
    # attempt afterward, with a misleading "file not found" from
    # unixODBC's driver manager that's actually libgssapi_krb5.so.2 being
    # an unresolved transitive dependency (`ldd` on the driver .so shows
    # it plainly; the pyodbc-side error does not).
    && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc-dev libgssapi-krb5-2 \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8010

# Binds to 127.0.0.1, not 0.0.0.0 - with docker-compose's network_mode:
# host (see ../docker-compose.yml), that's the same "internal only, Caddy
# is the sole public entry point" guarantee the non-Docker systemd setup
# had, not just a container-internal loopback.
CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8010"]
