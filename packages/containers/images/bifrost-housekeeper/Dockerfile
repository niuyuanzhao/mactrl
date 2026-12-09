# Slim housekeeper image for Bifrost accounting storage:
# pairs the pinned PostgreSQL 16 client tools with sqlite3 for verified config.db backups
# under a read-only root filesystem (no runtime `apk add`). Runtime identity is unchanged from
# the upstream base; compose drops ALL capabilities and sets no-new-privileges.
FROM postgres:16-alpine

RUN apk add --no-cache sqlite
