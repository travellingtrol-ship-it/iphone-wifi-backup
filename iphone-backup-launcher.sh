#!/bin/sh
# Copyright (C) 2026 The iPhone Wi-Fi Backup contributors
# SPDX-License-Identifier: GPL-3.0-or-later
set -eu
: "${IPHONE_BACKUP_PYTHON:?Set IPHONE_BACKUP_PYTHON in backup.env}"
exec "$IPHONE_BACKUP_PYTHON" "$HOME/bin/iphone-backup.py" "$@"
