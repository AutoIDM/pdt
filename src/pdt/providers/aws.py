"""AWS: jobs run on AWS Batch on Fargate; pdt runs no web app on AWS yet.

Imports only the standard library; see pdt.providers.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from pdt.providers.cloud import Cloud, Sizes


def _gib_steps(low: int, high: int, step: int = 1024) -> range:
    return range(low, high + 1, step)


# The Fargate task sizes
# (https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html).
# A job that sets none gets the smallest one.
JOB = Sizes(
    memory={Decimal("0.25"): (512, 1024, 2048), Decimal("0.5"): _gib_steps(1024, 4096),
            Decimal(1): _gib_steps(2048, 8192), Decimal(2): _gib_steps(4096, 16384),
            Decimal(4): _gib_steps(8192, 30720), Decimal(8): _gib_steps(16384, 61440, 4096),
            Decimal(16): _gib_steps(32768, 122880, 8192)},
    default_cpu=Decimal("0.25"),
)


def account_problem(account: str) -> str:
    """Why `account` is no AWS account ID, or "" when it is one or is empty."""
    # Deploy reads the account from the credentials and writes it back, so
    # validate only judges a value the user already set.
    account = account.strip()
    if account == "" or (len(account) == 12 and account.isdigit()):
        return ""
    return "That is not an AWS account ID. It is 12 digits, for example 123456789012."


def platform_problems(platform: Mapping[str, object]) -> list[str]:
    problem = account_problem(str(platform.get("account") or ""))
    return [f"platform.account: {problem}"] if problem else []


CLOUD = Cloud(job=JOB, web=None, platform_problems=platform_problems)
