"""
Example Patroni Monitoring DAG

This DAG demonstrates how to use custom Patroni operators and sensors.
"""

from datetime import datetime, timedelta
from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.providers.postgres.operators.postgres import PostgresOperator

# Import custom plugins
from sensors.patroni_health_sensor import PatroniHealthSensor, PatroniReplicationSensor
from operators.postgresql_batch_operator import PostgreSQLBatchOperator

default_args = {
    'owner': 'airflow',
    'depends_on_past': False,
    'start_date': datetime(2024, 1, 1),
    'email_on_failure': False,
    'email_on_retry': False,
    'retries': 3,
    'retry_delay': timedelta(minutes=5),
}


def check_patroni_status(**context):
    """Check and log Patroni status."""
    from hooks.patroni_hook import PatroniHook

    hook = PatroniHook(patroni_conn_id='patronidemo_patroni')
    status = hook.get_cluster_status()

    print(f"Cluster Status: {status}")
    print(f"Leader: {status.get('patroni', {}).get('scope')}")
    print(f"State: {status.get('state')}")
    print(f"Role: {status.get('role')}")

    return status


with DAG(
    'patroni_monitoring',
    default_args=default_args,
    description='Monitor Patroni cluster health and replication',
    schedule_interval=timedelta(minutes=15),
    catchup=False,
    tags=['patroni', 'monitoring', 'postgres'],
) as dag:

    # Check if Patroni is healthy
    check_health = PatroniHealthSensor(
        task_id='check_patroni_health',
        patroni_conn_id='patronidemo_patroni',
        poke_interval=30,
        timeout=300,
        mode='poke',
    )

    # Check replication lag
    check_replication = PatroniReplicationSensor(
        task_id='check_replication_lag',
        postgres_conn_id='patronidemo_primary',
        max_lag_seconds=10,
        poke_interval=30,
        timeout=300,
        mode='poke',
    )

    # Get Patroni status
    get_status = PythonOperator(
        task_id='get_patroni_status',
        python_callable=check_patroni_status,
        provide_context=True,
    )

    # Execute maintenance queries
    maintenance_queries = PostgreSQLBatchOperator(
        task_id='run_maintenance',
        postgres_conn_id='patronidemo_primary',
        sql_statements=[
            "VACUUM ANALYZE;",
            "REINDEX DATABASE postgres;",
            "SELECT pg_stat_reset();",
        ],
        autocommit=True,
    )

    # Collect statistics
    collect_stats = PostgresOperator(
        task_id='collect_statistics',
        postgres_conn_id='patronidemo_primary',
        sql="""
            INSERT INTO monitoring.cluster_stats (
                collected_at,
                total_size,
                database_count,
                connection_count
            )
            SELECT
                NOW(),
                pg_database_size('postgres'),
                COUNT(*) FILTER (WHERE datname IS NOT NULL),
                (SELECT count(*) FROM pg_stat_activity)
            FROM pg_database;
        """,
    )

    # Task dependencies
    check_health >> check_replication >> get_status >> [maintenance_queries, collect_stats]


# Example DAG for backup operations
with DAG(
    'patroni_backup',
    default_args=default_args,
    description='Patroni backup operations',
    schedule_interval='0 2 * * *',  # Daily at 2 AM
    catchup=False,
    tags=['patroni', 'backup', 'postgres'],
) as backup_dag:

    # Check cluster health before backup
    pre_backup_health = PatroniHealthSensor(
        task_id='pre_backup_health_check',
        patroni_conn_id='patronidemo_patroni',
        poke_interval=30,
        timeout=300,
    )

    # Trigger backup (example using Barman)
    trigger_backup = PythonOperator(
        task_id='trigger_barman_backup',
        python_callable=lambda: print("Triggering Barman backup..."),
    )

    # Verify backup
    verify_backup = PythonOperator(
        task_id='verify_backup',
        python_callable=lambda: print("Verifying backup..."),
    )

    # Post-backup health check
    post_backup_health = PatroniHealthSensor(
        task_id='post_backup_health_check',
        patroni_conn_id='patronidemo_patroni',
        poke_interval=30,
        timeout=300,
    )

    pre_backup_health >> trigger_backup >> verify_backup >> post_backup_health
