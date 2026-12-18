"""AWS facts: the job sizes of AWS Batch on Fargate, and the AWS account ID check.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Sequence


def _gib_steps(low: int, high: int, step: int = 1024) -> range:
    return range(low, high + 1, step)


# The memory sizes, in MiB, that each vCPU count, in millicores, may have on Fargate, which
# AWS Batch runs jobs on, fewest vCPU first
# (https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html).
JOB_MEMORY: dict[int, Sequence[int]] = {
    250: (512, 1024, 2048), 500: _gib_steps(1024, 4096), 1000: _gib_steps(2048, 8192),
    2000: _gib_steps(4096, 16384), 4000: _gib_steps(8192, 30720),
    8000: _gib_steps(16384, 61440, 4096), 16000: _gib_steps(32768, 122880, 8192),
}
# The vCPU, in millicores, of a job that sets no job.resources: the smallest Fargate task.
JOB_DEFAULT_CPU = 250


def account_problem(account: str) -> str:
    """Why `account` is no AWS account ID, or "" when it is one or is empty."""
    # Deploy reads the account from the credentials and writes it back, so
    # validate only judges a value the user already set.
    account = account.strip()
    if account == "" or (len(account) == 12 and account.isdigit()):
        return ""
    return "That is not an AWS account ID. It is 12 digits, for example 123456789012."
