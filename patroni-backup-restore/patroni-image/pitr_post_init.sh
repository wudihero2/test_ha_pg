#!/bin/bash
# Patroni bootstrap.post_init: runs once on the new leader after a fresh initdb.
# Creates the pgBackRest stanza so WAL archiving starts working right away.
STANZA=${PGBACKREST_STANZA:-main}
pgbackrest --stanza="$STANZA" --log-level-console=info stanza-create || true
exit 0
