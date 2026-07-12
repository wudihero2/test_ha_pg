#!/bin/bash
set -euo pipefail

# Task Failure Listener Setup Script

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

echo -e "${GREEN}Task Failure Listener Setup${NC}"
echo "=========================================="

# Function to check if running in Airflow container
check_airflow() {
    if ! command -v airflow &> /dev/null; then
        echo -e "${RED}Error: airflow command not found${NC}"
        echo "Please run this script inside an Airflow container"
        exit 1
    fi
}

# Function to set Airflow Variable
set_variable() {
    local key=$1
    local value=$2
    local description=$3

    echo -e "${YELLOW}Setting variable: ${key}${NC}"
    airflow variables set "${key}" "${value}" --description "${description}"
}

# Main setup
main() {
    check_airflow

    echo ""
    echo "This script will configure the Task Failure Listener."
    echo ""

    # Prompt for Slack configuration
    read -p "Enable Slack notifications? (y/N) " -n 1 -r
    echo
    SLACK_ENABLED=false
    SLACK_WEBHOOK=""

    if [[ $REPLY =~ ^[Yy]$ ]]; then
        SLACK_ENABLED=true
        read -p "Enter Slack Webhook URL: " SLACK_WEBHOOK
    fi

    # Prompt for Email configuration
    read -p "Enable Email notifications? (y/N) " -n 1 -r
    echo
    EMAIL_ENABLED=false
    EMAIL_TO=""

    if [[ $REPLY =~ ^[Yy]$ ]]; then
        EMAIL_ENABLED=true
        read -p "Enter email addresses (comma-separated): " EMAIL_TO
    fi

    # Prompt for Webhook configuration
    read -p "Enable Webhook notifications? (y/N) " -n 1 -r
    echo
    WEBHOOK_ENABLED=false
    WEBHOOK_URL=""

    if [[ $REPLY =~ ^[Yy]$ ]]; then
        WEBHOOK_ENABLED=true
        read -p "Enter Webhook URL: " WEBHOOK_URL
    fi

    # Create notification config JSON
    NOTIFICATION_CONFIG=$(cat <<EOF
{
  "slack_enabled": ${SLACK_ENABLED},
  "slack_webhook_url": "${SLACK_WEBHOOK}",
  "email_enabled": ${EMAIL_ENABLED},
  "email_to": ["${EMAIL_TO//,/\",\"}"],
  "webhook_enabled": ${WEBHOOK_ENABLED},
  "webhook_url": "${WEBHOOK_URL}"
}
EOF
)

    # Set notification configuration
    set_variable "task_failure_notification" "${NOTIFICATION_CONFIG}" "Task failure notification configuration"

    # Prompt for database logging
    read -p "Enable database logging? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        read -p "Enter database connection string: " DB_CONN
        set_variable "failure_log_db_conn" "${DB_CONN}" "Database connection for failure logging"
    fi

    # Prompt for Alertmanager
    read -p "Enable Alertmanager integration? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        read -p "Enter Alertmanager URL: " ALERTMANAGER_URL
        set_variable "alertmanager_url" "${ALERTMANAGER_URL}" "Prometheus Alertmanager URL"
    fi

    # Set environment
    read -p "Enter environment name (default: production): " ENVIRONMENT
    ENVIRONMENT=${ENVIRONMENT:-production}
    set_variable "environment" "${ENVIRONMENT}" "Current environment"

    echo ""
    echo -e "${GREEN}✓ Configuration completed!${NC}"
    echo ""
    echo "Configured variables:"
    echo "  - task_failure_notification"
    [ -n "${DB_CONN:-}" ] && echo "  - failure_log_db_conn"
    [ -n "${ALERTMANAGER_URL:-}" ] && echo "  - alertmanager_url"
    echo "  - environment"
    echo ""
    echo "To test the listener, run:"
    echo "  airflow dags trigger test_failure_listener"
    echo ""
    echo "For more information, see:"
    echo "  /opt/airflow/docs/TASK_FAILURE_LISTENER.md"
}

main "$@"
