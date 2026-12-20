# Airflow image with stacpipe installed from the repository source.
FROM apache/airflow:slim-3.4.1-python3.12

ARG AIRFLOW_VERSION=3.4.1
ARG PYTHON_VERSION=3.12

USER airflow
COPY --chown=airflow:0 pyproject.toml README.md /opt/stacpipe/
COPY --chown=airflow:0 src /opt/stacpipe/src

# Install against the Airflow constraints so stacpipe's dependencies stay compatible with Airflow.
# The slim image omits the Postgres driver needed by the metadata database.
RUN pip install --no-cache-dir \
    --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-${AIRFLOW_VERSION}/constraints-${PYTHON_VERSION}.txt" \
    "psycopg[binary]==3.3.9" \
    /opt/stacpipe
