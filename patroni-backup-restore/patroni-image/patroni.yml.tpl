# Rendered by entrypoint.sh with envsubst on every Patroni start.
# DCS, scope, name and passwords come from PATRONI_* environment variables
# (PATRONI_ETCD3_HOSTS in the lab, PATRONI_KUBERNETES_* on K8s).
# pgBackRest options come from PGBACKREST_* environment variables (repo, S3 keys, pg1-path).
bootstrap:
  # initdb normally; "pitr" only while the PITR console has written pitr.request
  method: ${BOOTSTRAP_METHOD}
  pitr:
    command: /usr/local/bin/pitr_bootstrap.sh
    no_params: true
    keep_existing_recovery_conf: true
  initdb:
  - encoding: UTF8
  - data-checksums
  post_init: /usr/local/bin/pitr_post_init.sh
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        wal_level: replica
        wal_log_hints: 'on'
        archive_mode: 'on'
        archive_command: 'pgbackrest --stanza=${PGBACKREST_STANZA} archive-push %p'
        archive_timeout: 60
        max_wal_senders: 10
        max_replication_slots: 10
        summarize_wal: 'on'
      pg_hba:
      - local all all trust
      - host replication ${PATRONI_REPLICATION_USERNAME} 0.0.0.0/0 scram-sha-256
      - host all all 0.0.0.0/0 scram-sha-256

restapi:
  listen: 0.0.0.0:8008
  connect_address: ${PITR_CONNECT_HOST}:8008

postgresql:
  listen: 0.0.0.0:5432
  connect_address: ${PITR_CONNECT_HOST}:5432
  data_dir: /home/postgres/pgdata/pgroot/data
  bin_dir: /usr/lib/postgresql/18/bin
  pgpass: /tmp/pgpass
  # new / rebuilt replicas come from the pgBackRest repo; pg_basebackup is the fallback
  create_replica_methods:
  - pgbackrest
  - basebackup
  pgbackrest:
    command: pgbackrest --stanza=${PGBACKREST_STANZA} --delta restore
    keep_data: true
    no_leader: true
    no_params: true
  basebackup:
    checkpoint: fast
  recovery_conf:
    restore_command: pgbackrest --stanza=${PGBACKREST_STANZA} archive-get %f "%p"
