"""
Task Failure Listener Configuration Example

Use this script to set up Airflow Variables for the task failure listener.
"""

from airflow.models import Variable
import json

# ============================================================================
# Notification Configuration
# ============================================================================

notification_config = {
    # Slack Configuration
    "slack_enabled": True,
    "slack_webhook_url": "https://hooks.slack.com/services/YOUR/WEBHOOK/URL",

    # Email Configuration
    "email_enabled": True,
    "email_to": [
        "data-team@example.com",
        "oncall@example.com"
    ],

    # Webhook Configuration (for custom integrations)
    "webhook_enabled": False,
    "webhook_url": "https://your-api.example.com/webhooks/airflow-failure",
}

# Set the notification configuration variable
Variable.set(
    "task_failure_notification",
    json.dumps(notification_config),
    description="Configuration for task failure notifications"
)

# ============================================================================
# Database Logging Configuration
# ============================================================================

# Optional: Set custom database for failure logging
# If not set, failures won't be logged to database
failure_log_db_conn = "postgresql://airflow:password@patronidemo-primary:5432/airflow_monitoring"

Variable.set(
    "failure_log_db_conn",
    failure_log_db_conn,
    description="Database connection for logging task failures"
)

# ============================================================================
# Alertmanager Configuration
# ============================================================================

# Optional: Set Prometheus Alertmanager URL
alertmanager_url = "http://alertmanager.monitoring.svc.cluster.local:9093"

Variable.set(
    "alertmanager_url",
    alertmanager_url,
    description="Prometheus Alertmanager URL for creating alerts"
)

# ============================================================================
# Environment Configuration
# ============================================================================

Variable.set(
    "environment",
    "production",
    description="Current environment (production, staging, development)"
)

print("✓ Task failure listener configuration set successfully!")
print("\nConfigured variables:")
print("  - task_failure_notification")
print("  - failure_log_db_conn")
print("  - alertmanager_url")
print("  - environment")
