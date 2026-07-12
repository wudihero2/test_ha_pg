# Custom Airflow Dockerfile with Plugins Support
FROM apache/airflow:2.10.3-python3.11

USER airflow

# Copy custom plugins
COPY --chown=airflow:root ./airflow/plugins/ ${AIRFLOW_HOME}/plugins/

# Copy DAGs (optional, can also be mounted as volume)
COPY --chown=airflow:root ./airflow/dags/ ${AIRFLOW_HOME}/dags/

# Set PYTHONPATH to include plugins
ENV PYTHONPATH="${PYTHONPATH}:${AIRFLOW_HOME}/plugins"

# Ensure correct permissions
USER root
RUN chown -R airflow:root ${AIRFLOW_HOME}/plugins \
    && chown -R airflow:root ${AIRFLOW_HOME}/dags \
    && chmod -R 755 ${AIRFLOW_HOME}/plugins \
    && chmod -R 755 ${AIRFLOW_HOME}/dags

USER airflow
