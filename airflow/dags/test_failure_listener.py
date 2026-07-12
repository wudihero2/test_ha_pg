"""
Test DAG for Task Failure Listener

This DAG demonstrates the task failure listener in action.
It contains intentionally failing tasks to trigger the listener.
"""

from datetime import datetime, timedelta
from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.operators.bash import BashOperator
from airflow.providers.postgres.operators.postgres import PostgresOperator

default_args = {
    'owner': 'airflow',
    'depends_on_past': False,
    'start_date': datetime(2024, 1, 1),
    'email_on_failure': False,  # We use listener instead
    'email_on_retry': False,
    'retries': 2,
    'retry_delay': timedelta(minutes=1),
}


def task_that_will_fail():
    """This task will raise an exception."""
    import time
    time.sleep(5)  # Simulate some work
    raise Exception("Intentional failure for testing listener!")


def task_that_will_succeed():
    """This task will succeed."""
    print("This task completed successfully!")
    return "Success"


with DAG(
    'test_failure_listener',
    default_args=default_args,
    description='Test DAG for failure listener',
    schedule_interval=None,  # Manual trigger only
    catchup=False,
    tags=['test', 'listener', 'failure'],
) as dag:

    # Task 1: This will succeed
    success_task = PythonOperator(
        task_id='task_will_succeed',
        python_callable=task_that_will_succeed,
    )

    # Task 2: This will fail with Python exception
    python_failure_task = PythonOperator(
        task_id='task_will_fail_python',
        python_callable=task_that_will_fail,
    )

    # Task 3: This will fail with Bash command
    bash_failure_task = BashOperator(
        task_id='task_will_fail_bash',
        bash_command='exit 1',  # Non-zero exit code
    )

    # Task 4: This will fail with SQL error
    sql_failure_task = PostgresOperator(
        task_id='task_will_fail_sql',
        postgres_conn_id='patronidemo_primary',
        sql='SELECT * FROM non_existent_table;',  # Table doesn't exist
    )

    # Task 5: This will timeout and fail
    timeout_failure_task = BashOperator(
        task_id='task_will_timeout',
        bash_command='sleep 60',
        execution_timeout=timedelta(seconds=5),  # Will timeout after 5 seconds
    )

    # Task dependencies - all tasks run independently
    success_task
    python_failure_task
    bash_failure_task
    sql_failure_task
    timeout_failure_task


# ============================================================================
# Example: DAG with custom failure callback
# ============================================================================

def custom_failure_callback(context):
    """
    Custom callback function that is called when a task fails.
    This works in addition to the listener.
    """
    ti = context['task_instance']
    print(f"Custom callback: Task {ti.dag_id}.{ti.task_id} failed!")
    print(f"Exception: {context.get('exception')}")
    print(f"Reason: {context.get('reason')}")


with DAG(
    'test_failure_with_callback',
    default_args=default_args,
    description='Test DAG with both listener and callback',
    schedule_interval=None,
    catchup=False,
    tags=['test', 'listener', 'callback'],
) as callback_dag:

    failing_task_with_callback = PythonOperator(
        task_id='failing_task',
        python_callable=task_that_will_fail,
        on_failure_callback=custom_failure_callback,  # Additional callback
    )


# ============================================================================
# Example: Critical DAG that should trigger high-priority alerts
# ============================================================================

with DAG(
    'patroni_critical_task',
    default_args=default_args,
    description='Critical task that triggers high-priority alerts on failure',
    schedule_interval='0 * * * *',  # Hourly
    catchup=False,
    tags=['critical', 'patroni', 'production'],
) as critical_dag:

    critical_health_check = PythonOperator(
        task_id='critical_health_check',
        python_callable=lambda: (_ for _ in ()).throw(Exception("Critical health check failed!")),
    )
