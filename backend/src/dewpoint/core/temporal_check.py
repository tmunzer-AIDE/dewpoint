# SPDX-License-Identifier: Apache-2.0
"""What `dewpoint temporal check` reads in Temporal's own description of the namespace: a retention of at most 30
days and archival disabled for history and visibility (a retired key's payload floor counts on histories going with
the retention), and a connection whose TLS was verified, never plaintext."""

from temporalio.api.enums.v1 import ArchivalState
from temporalio.api.workflowservice.v1 import DescribeNamespaceResponse

MAX_RETENTION_S = 30 * 86400


def problems(answer: DescribeNamespaceResponse, *, plaintext: bool) -> list[str]:
    found: list[str] = []
    if plaintext:
        found.append("plaintext: TLS isn't verified (DEWPOINT_TEMPORAL_PLAINTEXT)")
    config = answer.config
    if not config.HasField("workflow_execution_retention_ttl"):
        found.append("no retention reported")
    else:
        ttl = config.workflow_execution_retention_ttl
        if not 0 <= ttl.nanos <= 999_999_999:  # Temporal stores them unchecked and reads more as seconds
            found.append("malformed retention (nanos beyond a second)")
        elif ttl.seconds > MAX_RETENTION_S:
            found.append(f"retention of {ttl.seconds // 86400} days, above 30")
        elif ttl.seconds == MAX_RETENTION_S and ttl.nanos > 0:
            found.append("retention above 30 days (by a fraction of a second)")
    for name, state in (("history", config.history_archival_state),
                        ("visibility", config.visibility_archival_state)):  # fmt: skip
        if state == ArchivalState.ARCHIVAL_STATE_ENABLED:
            found.append(f"{name} archival enabled: archival must stay disabled")
    return found
