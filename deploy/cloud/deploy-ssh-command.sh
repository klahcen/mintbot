#!/bin/sh
# Install root-owned as /usr/local/libexec/mintbot-deploy-ssh (0755).
set -eu
[ "${SSH_ORIGINAL_COMMAND:-}" = deploy-paper ] || exit 1
exec /usr/bin/sudo -n /usr/local/libexec/mintbot-deploy
