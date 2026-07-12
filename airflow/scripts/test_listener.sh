#!/bin/bash
set -euo pipefail

# Task Failure Listener Test Script

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}Task Failure Listener Test Suite${NC}"
echo "=========================================="

# Check if airflow command is available
if ! command -v airflow &> /dev/null; then
    echo -e "${RED}Error: airflow command not found${NC}"
    exit 1
fi

# Test 1: Check if listener is registered
echo ""
echo -e "${YELLOW}Test 1: Checking if listener is registered${NC}"
if airflow plugins | grep -q "event_listeners_plugin"; then
    echo -e "${GREEN}✓ Listener plugin is registered${NC}"
else
    echo -e "${RED}✗ Listener plugin is NOT registered${NC}"
    echo "Check if /opt/airflow/plugins/listeners/ exists and is readable"
    exit 1
fi

# Test 2: Check configuration variables
echo ""
echo -e "${YELLOW}Test 2: Checking configuration variables${NC}"

check_variable() {
    local var_name=$1
    local required=$2

    if airflow variables get "${var_name}" &> /dev/null; then
        echo -e "${GREEN}✓ Variable '${var_name}' is set${NC}"
        return 0
    else
        if [ "${required}" = "true" ]; then
            echo -e "${RED}✗ Variable '${var_name}' is NOT set (required)${NC}"
            return 1
        else
            echo -e "${YELLOW}⚠ Variable '${var_name}' is NOT set (optional)${NC}"
            return 0
        fi
    fi
}

check_variable "task_failure_notification" "true"
check_variable "failure_log_db_conn" "false"
check_variable "alertmanager_url" "false"
check_variable "environment" "true"

# Test 3: Check if test DAG exists
echo ""
echo -e "${YELLOW}Test 3: Checking if test DAG exists${NC}"
if airflow dags list | grep -q "test_failure_listener"; then
    echo -e "${GREEN}✓ Test DAG exists${NC}"
else
    echo -e "${RED}✗ Test DAG not found${NC}"
    echo "Check if /opt/airflow/dags/test_failure_listener.py exists"
    exit 1
fi

# Test 4: Trigger test DAG
echo ""
echo -e "${YELLOW}Test 4: Triggering test DAG${NC}"
read -p "Do you want to trigger the test DAG? (y/N) " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    RUN_ID=$(date +%Y%m%d%H%M%S)
    echo "Triggering test_failure_listener with run_id: ${RUN_ID}"

    airflow dags trigger test_failure_listener --run-id "test_${RUN_ID}"

    echo ""
    echo -e "${BLUE}Waiting for tasks to fail...${NC}"
    sleep 10

    echo ""
    echo -e "${YELLOW}Checking task states:${NC}"
    airflow tasks states-for-dag-run test_failure_listener "test_${RUN_ID}"

    echo ""
    echo -e "${BLUE}To view logs, run:${NC}"
    echo "  airflow tasks logs test_failure_listener task_will_fail_python test_${RUN_ID}"

    echo ""
    echo -e "${BLUE}To check scheduler logs for listener output, run:${NC}"
    echo "  kubectl logs -n airflow airflow-scheduler-0 --tail=100 | grep -i 'task failure'"
fi

# Test 5: Check database table (if configured)
echo ""
echo -e "${YELLOW}Test 5: Checking failure log database${NC}"
if airflow variables get failure_log_db_conn &> /dev/null; then
    DB_CONN=$(airflow variables get failure_log_db_conn)
    echo "Database connection configured: ${DB_CONN}"

    # Try to connect and check table
    read -p "Do you want to check the database table? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        echo "Checking if table exists..."
        # Extract database details from connection string
        # This is a simple check - in production, use proper psql command
        echo "Run this command to check the table:"
        echo "  psql '${DB_CONN}' -c \"SELECT COUNT(*) FROM airflow_task_failures;\""
    fi
else
    echo -e "${YELLOW}⚠ Database logging not configured${NC}"
fi

# Test 6: Display configuration
echo ""
echo -e "${YELLOW}Test 6: Current Configuration${NC}"
echo ""
echo "Notification Config:"
airflow variables get task_failure_notification | python3 -m json.tool 2>/dev/null || echo "Not set or invalid JSON"

echo ""
echo "Environment:"
airflow variables get environment

# Summary
echo ""
echo "=========================================="
echo -e "${BLUE}Test Summary${NC}"
echo "=========================================="
echo ""
echo "Next steps:"
echo "1. Check Airflow UI: http://localhost:8080 (or your Airflow URL)"
echo "2. Monitor scheduler logs for listener output"
echo "3. If Slack is configured, check your Slack channel"
echo "4. If Email is configured, check your inbox"
echo "5. Query the failure log database (if configured)"
echo ""
echo "For more information, see:"
echo "  /opt/airflow/docs/TASK_FAILURE_LISTENER.md"
