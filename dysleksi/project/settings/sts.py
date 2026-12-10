# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
import os

from project.util import strtobool

STS = {
    "sts_enabled": strtobool(os.environ.get("STS_ENABLED", "False")),
    "sts_base_url": os.environ.get("STS_BASE_URL"),
    "dafo_base_url": os.environ.get("DAFO_BASE_URL"),
    "sts_username": os.environ.get("STS_USERNAME"),
    "sts_password": os.environ.get("STS_PASSWORD"),
}
