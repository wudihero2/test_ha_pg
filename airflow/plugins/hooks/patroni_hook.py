"""
Patroni Hook

Custom hook for interacting with Patroni REST API.
"""

import requests
from typing import Any, Optional
from airflow.hooks.base import BaseHook


class PatroniHook(BaseHook):
    """
    Hook for interacting with Patroni REST API.

    :param patroni_conn_id: Connection ID for Patroni
    :param timeout: Request timeout in seconds
    """

    conn_name_attr = 'patroni_conn_id'
    default_conn_name = 'patroni_default'
    conn_type = 'http'
    hook_name = 'Patroni'

    def __init__(
        self,
        patroni_conn_id: str = default_conn_name,
        timeout: int = 30,
    ) -> None:
        super().__init__()
        self.patroni_conn_id = patroni_conn_id
        self.timeout = timeout
        self.base_url: Optional[str] = None

    def get_conn(self) -> requests.Session:
        """Returns a requests Session object."""
        session = requests.Session()

        conn = self.get_connection(self.patroni_conn_id)
        self.base_url = f"{conn.schema or 'http'}://{conn.host}:{conn.port or 8008}"

        if conn.login:
            session.auth = (conn.login, conn.password)

        return session

    def get_cluster_status(self) -> dict[str, Any]:
        """
        Get the cluster status from Patroni.

        :return: Cluster status as dictionary
        """
        session = self.get_conn()
        url = f"{self.base_url}/patroni"

        self.log.info(f"Getting cluster status from {url}")
        response = session.get(url, timeout=self.timeout)
        response.raise_for_status()

        return response.json()

    def get_leader(self) -> Optional[str]:
        """
        Get the current leader node name.

        :return: Leader node name or None
        """
        status = self.get_cluster_status()
        return status.get('patroni', {}).get('scope')

    def is_healthy(self) -> bool:
        """
        Check if the Patroni node is healthy.

        :return: True if healthy, False otherwise
        """
        session = self.get_conn()
        url = f"{self.base_url}/health"

        try:
            response = session.get(url, timeout=self.timeout)
            return response.status_code == 200
        except Exception as e:
            self.log.error(f"Health check failed: {str(e)}")
            return False

    def switchover(
        self,
        leader: str,
        candidate: Optional[str] = None,
        scheduled_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Initiate a switchover.

        :param leader: Current leader name
        :param candidate: Target candidate for new leader
        :param scheduled_at: ISO 8601 timestamp for scheduled switchover
        :return: Switchover response
        """
        session = self.get_conn()
        url = f"{self.base_url}/switchover"

        data = {"leader": leader}
        if candidate:
            data["candidate"] = candidate
        if scheduled_at:
            data["scheduled_at"] = scheduled_at

        self.log.info(f"Initiating switchover: {data}")
        response = session.post(url, json=data, timeout=self.timeout)
        response.raise_for_status()

        return response.json()

    def restart(self, role: Optional[str] = None) -> dict[str, Any]:
        """
        Restart PostgreSQL on the node.

        :param role: Restart only specific role (master/replica)
        :return: Restart response
        """
        session = self.get_conn()
        url = f"{self.base_url}/restart"

        data = {}
        if role:
            data["role"] = role

        self.log.info(f"Restarting node: {data}")
        response = session.post(url, json=data, timeout=self.timeout)
        response.raise_for_status()

        return response.json()
