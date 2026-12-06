"""Settings, all from environment variables (see README)."""
import os


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Config:
    executor = os.environ.get("PITR_EXECUTOR", "docker")          # docker | k8s
    # Clusters are discovered: every node carries a label whose value is its cluster name.
    stanza = os.environ.get("PITR_STANZA", "main")                # fallback when a node has no PGBACKREST_STANZA
    clusters = [c for c in os.environ.get("PITR_CLUSTERS", "").replace(",", " ").split() if c]  # optional allow list

    # docker executor: containers with this label are nodes; its value is the cluster name
    docker_label = os.environ.get("PITR_DOCKER_LABEL", "pitr.cluster")
    # k8s executor: pods matching the selector are nodes; the cluster label's value is the cluster name
    k8s_namespace = os.environ.get("PITR_K8S_NAMESPACE", "default")
    k8s_selector = os.environ.get("PITR_K8S_SELECTOR", "application=patroni")
    k8s_cluster_label = os.environ.get("PITR_K8S_CLUSTER_LABEL", "cluster-name")
    k8s_container = os.environ.get("PITR_K8S_CONTAINER", "")       # empty: the container named like the cluster, else the first

    # paths inside the database nodes (match lab/image and deploy/k8s)
    node_volume = os.environ.get("PITR_NODE_VOLUME", "/home/postgres/pgdata")
    node_data_dir = os.environ.get("PITR_NODE_DATA_DIR", "/home/postgres/pgdata/pgroot/data")
    node_patroni_config = os.environ.get("PITR_NODE_PATRONI_CONFIG", "/home/postgres/patroni.yml")
    node_pg_socket = os.environ.get("PITR_NODE_PG_SOCKET", "/var/run/postgresql")

    restore_timeout = _int("PITR_RESTORE_TIMEOUT", 3600)          # seconds for restore + WAL replay
    backup_timeout = _int("PITR_BACKUP_TIMEOUT", 7200)
    replica_timeout = _int("PITR_REPLICA_TIMEOUT", 3600)

    approval_ttl_hours = _int("PITR_APPROVAL_TTL_HOURS", 4)       # a pending restore request lapses after this

    secret_key = os.environ.get("PITR_SECRET_KEY", "")
    # accounts live in SQLite; these only matter while the account table is empty (first start)
    users_file = os.environ.get("PITR_USERS_FILE", "")             # 1.1 users.txt to import once
    bootstrap_admin = os.environ.get("PITR_BOOTSTRAP_ADMIN", "admin")
    bootstrap_password = os.environ.get("PITR_BOOTSTRAP_PASSWORD", "admin")   # empty: generate a temporary password
    self_signup = os.environ.get("PITR_SELF_SIGNUP", "1") not in ("0", "false", "no")
    data_dir = os.environ.get("PITR_DATA_DIR", "./var")           # sqlite: audit + jobs
    # Optional S3-compatible storage for manual SQLite backups. Credentials come from each request.
    sqlite_s3_endpoint = os.environ.get("PITR_SQLITE_S3_ENDPOINT", "")  # fixed HTTPS URL; empty disables S3
    sqlite_s3_region = os.environ.get("PITR_SQLITE_S3_REGION", "us-east-1")
    sqlite_s3_bucket = os.environ.get("PITR_SQLITE_S3_BUCKET", "")      # form default only
    sqlite_s3_prefix = os.environ.get("PITR_SQLITE_S3_PREFIX", "pitr-console/")
    sqlite_s3_ca_file = os.environ.get("PITR_SQLITE_S3_CA_FILE", "")    # empty: standard CA trust
    default_tz = os.environ.get("PITR_TZ", "Asia/Taipei")
    env_label = os.environ.get("PITR_ENV_LABEL", "")              # e.g. PROD / UAT / LAB
    session_hours = _int("PITR_SESSION_HOURS", 8)
    proxy_hops = _int("PITR_PROXY_HOPS", 0)                     # only enable behind trusted ingress proxies


VERSION = "1.4.0"
