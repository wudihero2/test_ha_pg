"""
Task Failure Event Listener

This listener is triggered when a task fails and can perform various actions:
- Log to database
- Send notifications (Slack, Email, etc.)
- Create alerts
- Execute custom failure handling logic
"""

import logging
from datetime import datetime
from typing import Optional

from airflow.listeners import hookimpl
from airflow.models import TaskInstance
from airflow.utils.state import State

logger = logging.getLogger(__name__)


class TaskFailureListener:
    """
    Listener for task failure events.

    This class implements Airflow's listener hooks to handle task failures.
    """

    @staticmethod
    @hookimpl
    def on_task_instance_failed(
        previous_state: Optional[State],
        task_instance: TaskInstance,
        session=None,
    ):
        """
        Called when a task instance fails.

        :param previous_state: Previous state of the task instance
        :param task_instance: The failed task instance
        :param session: SQLAlchemy session
        """
        logger.info(f"Task failure detected: {task_instance.task_id}")

        # Gather failure information
        failure_info = {
            'dag_id': task_instance.dag_id,
            'task_id': task_instance.task_id,
            'execution_date': task_instance.execution_date,
            'start_date': task_instance.start_date,
            'end_date': task_instance.end_date,
            'duration': task_instance.duration,
            'previous_state': previous_state,
            'current_state': task_instance.state,
            'try_number': task_instance.try_number,
            'max_tries': task_instance.max_tries,
            'hostname': task_instance.hostname,
            'operator': task_instance.operator,
            'log_url': task_instance.log_url,
        }

        # Log failure details
        logger.error(
            f"Task Failed: {failure_info['dag_id']}.{failure_info['task_id']} "
            f"(attempt {failure_info['try_number']}/{failure_info['max_tries']})"
        )

        # Execute failure handlers
        try:
            # 1. Log to database
            TaskFailureListener._log_to_database(failure_info, session)

            # 2. Send notifications
            TaskFailureListener._send_notification(failure_info, task_instance)

            # 3. Create alert
            TaskFailureListener._create_alert(failure_info)

            # 4. Execute custom logic
            TaskFailureListener._execute_custom_logic(failure_info, task_instance)

        except Exception as e:
            logger.error(f"Error in failure handler: {str(e)}", exc_info=True)

    @staticmethod
    def _log_to_database(failure_info: dict, session=None):
        """
        Log failure information to database.

        :param failure_info: Dictionary containing failure details
        :param session: SQLAlchemy session
        """
        try:
            from airflow.models import Variable
            from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, DateTime, Text
            from sqlalchemy.orm import sessionmaker

            # Get database connection from Airflow Variable or use default
            db_conn = Variable.get("failure_log_db_conn", default_var=None)

            if db_conn:
                engine = create_engine(db_conn)
                Session = sessionmaker(bind=engine)
                db_session = Session()

                # Create or get failure_log table
                metadata = MetaData()
                failure_log = Table(
                    'airflow_task_failures',
                    metadata,
                    Column('id', Integer, primary_key=True, autoincrement=True),
                    Column('dag_id', String(250), nullable=False),
                    Column('task_id', String(250), nullable=False),
                    Column('execution_date', DateTime, nullable=False),
                    Column('failed_at', DateTime, default=datetime.utcnow),
                    Column('try_number', Integer),
                    Column('max_tries', Integer),
                    Column('duration', Integer),
                    Column('operator', String(100)),
                    Column('hostname', String(250)),
                    Column('log_url', Text),
                    Column('previous_state', String(50)),
                    extend_existing=True
                )

                # Create table if not exists
                metadata.create_all(engine)

                # Insert failure record
                insert_stmt = failure_log.insert().values(
                    dag_id=failure_info['dag_id'],
                    task_id=failure_info['task_id'],
                    execution_date=failure_info['execution_date'],
                    try_number=failure_info['try_number'],
                    max_tries=failure_info['max_tries'],
                    duration=failure_info['duration'],
                    operator=failure_info['operator'],
                    hostname=failure_info['hostname'],
                    log_url=failure_info['log_url'],
                    previous_state=str(failure_info['previous_state']),
                )

                db_session.execute(insert_stmt)
                db_session.commit()
                db_session.close()

                logger.info(f"Logged failure to database: {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to log to database: {str(e)}", exc_info=True)

    @staticmethod
    def _send_notification(failure_info: dict, task_instance: TaskInstance):
        """
        Send notifications about task failure.

        :param failure_info: Dictionary containing failure details
        :param task_instance: The failed task instance
        """
        try:
            from airflow.models import Variable
            import json

            # Get notification configuration
            notification_config = Variable.get("task_failure_notification", default_var="{}", deserialize_json=True)

            # Send Slack notification
            if notification_config.get('slack_enabled', False):
                TaskFailureListener._send_slack_notification(failure_info, notification_config)

            # Send Email notification
            if notification_config.get('email_enabled', False):
                TaskFailureListener._send_email_notification(failure_info, notification_config)

            # Send webhook notification
            if notification_config.get('webhook_enabled', False):
                TaskFailureListener._send_webhook_notification(failure_info, notification_config)

        except Exception as e:
            logger.error(f"Failed to send notification: {str(e)}", exc_info=True)

    @staticmethod
    def _send_slack_notification(failure_info: dict, config: dict):
        """Send Slack notification."""
        try:
            import requests

            slack_webhook = config.get('slack_webhook_url')
            if not slack_webhook:
                return

            message = {
                "text": f"❌ Task Failed: {failure_info['dag_id']}.{failure_info['task_id']}",
                "blocks": [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": "🚨 Airflow Task Failure Alert"
                        }
                    },
                    {
                        "type": "section",
                        "fields": [
                            {
                                "type": "mrkdwn",
                                "text": f"*DAG:*\n{failure_info['dag_id']}"
                            },
                            {
                                "type": "mrkdwn",
                                "text": f"*Task:*\n{failure_info['task_id']}"
                            },
                            {
                                "type": "mrkdwn",
                                "text": f"*Execution Date:*\n{failure_info['execution_date']}"
                            },
                            {
                                "type": "mrkdwn",
                                "text": f"*Attempt:*\n{failure_info['try_number']}/{failure_info['max_tries']}"
                            },
                            {
                                "type": "mrkdwn",
                                "text": f"*Duration:*\n{failure_info['duration']}s"
                            },
                            {
                                "type": "mrkdwn",
                                "text": f"*Hostname:*\n{failure_info['hostname']}"
                            }
                        ]
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f"<{failure_info['log_url']}|View Logs>"
                        }
                    }
                ]
            }

            response = requests.post(slack_webhook, json=message, timeout=10)
            response.raise_for_status()

            logger.info(f"Slack notification sent for {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to send Slack notification: {str(e)}", exc_info=True)

    @staticmethod
    def _send_email_notification(failure_info: dict, config: dict):
        """Send Email notification."""
        try:
            from airflow.utils.email import send_email

            to_emails = config.get('email_to', [])
            if not to_emails:
                return

            subject = f"Airflow Task Failed: {failure_info['dag_id']}.{failure_info['task_id']}"

            html_content = f"""
            <html>
            <body>
                <h2>🚨 Airflow Task Failure Alert</h2>
                <table border="1" cellpadding="5" cellspacing="0">
                    <tr><th>DAG ID</th><td>{failure_info['dag_id']}</td></tr>
                    <tr><th>Task ID</th><td>{failure_info['task_id']}</td></tr>
                    <tr><th>Execution Date</th><td>{failure_info['execution_date']}</td></tr>
                    <tr><th>Failed At</th><td>{failure_info['end_date']}</td></tr>
                    <tr><th>Attempt</th><td>{failure_info['try_number']}/{failure_info['max_tries']}</td></tr>
                    <tr><th>Duration</th><td>{failure_info['duration']} seconds</td></tr>
                    <tr><th>Operator</th><td>{failure_info['operator']}</td></tr>
                    <tr><th>Hostname</th><td>{failure_info['hostname']}</td></tr>
                </table>
                <br>
                <a href="{failure_info['log_url']}">View Logs</a>
            </body>
            </html>
            """

            send_email(
                to=to_emails,
                subject=subject,
                html_content=html_content,
            )

            logger.info(f"Email notification sent for {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to send email notification: {str(e)}", exc_info=True)

    @staticmethod
    def _send_webhook_notification(failure_info: dict, config: dict):
        """Send webhook notification."""
        try:
            import requests

            webhook_url = config.get('webhook_url')
            if not webhook_url:
                return

            payload = {
                'event': 'task_failure',
                'timestamp': datetime.utcnow().isoformat(),
                'data': {
                    'dag_id': failure_info['dag_id'],
                    'task_id': failure_info['task_id'],
                    'execution_date': str(failure_info['execution_date']),
                    'try_number': failure_info['try_number'],
                    'max_tries': failure_info['max_tries'],
                    'duration': failure_info['duration'],
                    'operator': failure_info['operator'],
                    'hostname': failure_info['hostname'],
                    'log_url': failure_info['log_url'],
                }
            }

            response = requests.post(webhook_url, json=payload, timeout=10)
            response.raise_for_status()

            logger.info(f"Webhook notification sent for {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to send webhook notification: {str(e)}", exc_info=True)

    @staticmethod
    def _create_alert(failure_info: dict):
        """
        Create alert for monitoring system.

        :param failure_info: Dictionary containing failure details
        """
        try:
            from airflow.models import Variable
            import requests

            # Get alerting configuration
            alertmanager_url = Variable.get("alertmanager_url", default_var=None)

            if not alertmanager_url:
                return

            # Create Prometheus Alertmanager alert
            alert = {
                'labels': {
                    'alertname': 'AirflowTaskFailure',
                    'severity': 'warning',
                    'dag_id': failure_info['dag_id'],
                    'task_id': failure_info['task_id'],
                    'hostname': failure_info['hostname'],
                    'environment': Variable.get('environment', default_var='production'),
                },
                'annotations': {
                    'summary': f"Task {failure_info['dag_id']}.{failure_info['task_id']} failed",
                    'description': (
                        f"Task {failure_info['task_id']} in DAG {failure_info['dag_id']} "
                        f"failed on attempt {failure_info['try_number']}/{failure_info['max_tries']}. "
                        f"Duration: {failure_info['duration']}s"
                    ),
                    'log_url': failure_info['log_url'],
                }
            }

            response = requests.post(
                f"{alertmanager_url}/api/v1/alerts",
                json=[alert],
                timeout=10
            )
            response.raise_for_status()

            logger.info(f"Alert created for {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to create alert: {str(e)}", exc_info=True)

    @staticmethod
    def _execute_custom_logic(failure_info: dict, task_instance: TaskInstance):
        """
        Execute custom failure handling logic.

        :param failure_info: Dictionary containing failure details
        :param task_instance: The failed task instance
        """
        try:
            # Example: Automatic retry with increased resources
            if failure_info['try_number'] < failure_info['max_tries']:
                logger.info(f"Task will be retried (attempt {failure_info['try_number'] + 1}/{failure_info['max_tries']})")

            # Example: Check if this is a critical DAG
            critical_dags = ['patroni_backup', 'patroni_monitoring']
            if failure_info['dag_id'] in critical_dags:
                logger.critical(f"CRITICAL: {failure_info['dag_id']} failed!")
                # Could trigger emergency procedures here

            # Example: Log metrics to time-series database
            TaskFailureListener._log_metrics(failure_info)

        except Exception as e:
            logger.error(f"Failed to execute custom logic: {str(e)}", exc_info=True)

    @staticmethod
    def _log_metrics(failure_info: dict):
        """Log failure metrics to monitoring system."""
        try:
            from prometheus_client import Counter, Histogram, Gauge
            from airflow.models import Variable

            # Define metrics (these should ideally be defined at module level)
            task_failure_counter = Counter(
                'airflow_task_failures_total',
                'Total number of task failures',
                ['dag_id', 'task_id', 'operator']
            )

            task_duration_histogram = Histogram(
                'airflow_task_duration_seconds',
                'Task execution duration',
                ['dag_id', 'task_id', 'state']
            )

            # Increment failure counter
            task_failure_counter.labels(
                dag_id=failure_info['dag_id'],
                task_id=failure_info['task_id'],
                operator=failure_info['operator']
            ).inc()

            # Record duration
            if failure_info['duration']:
                task_duration_histogram.labels(
                    dag_id=failure_info['dag_id'],
                    task_id=failure_info['task_id'],
                    state='failed'
                ).observe(failure_info['duration'])

            logger.info(f"Metrics logged for {failure_info['dag_id']}.{failure_info['task_id']}")

        except Exception as e:
            logger.error(f"Failed to log metrics: {str(e)}", exc_info=True)


# Register the listener
listener = TaskFailureListener()
