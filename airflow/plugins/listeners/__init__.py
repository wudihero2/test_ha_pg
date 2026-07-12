"""
Airflow Event Listeners

This module contains custom event listeners for Airflow.
"""

from airflow.plugins_manager import AirflowPlugin
from listeners.task_failure_listener import TaskFailureListener


class EventListenersPlugin(AirflowPlugin):
    """
    Plugin to register custom event listeners.
    """
    name = "event_listeners_plugin"
    listeners = [TaskFailureListener]


__all__ = ['EventListenersPlugin', 'TaskFailureListener']
