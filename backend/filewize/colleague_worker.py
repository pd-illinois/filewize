"""Optional separate dispatcher; never starts or reconfigures existing runtime processes."""

import argparse
import importlib
import logging
import re
import time
from datetime import UTC, datetime
from uuid import UUID

from azure.core.exceptions import AzureError
from filewize_agents.contracts import Role
from psycopg import OperationalError

from filewize.agent_authority import AgentAuthority
from filewize.agent_exchange import AuthorityProcessor
from filewize.colleague import FraudCollaborationService, HiredBinding
from filewize.config import Settings
from filewize.db import Database
from filewize.errors import CaseError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operator-id", type=UUID, required=True)
    parser.add_argument("--route-factory", required=True)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*:[a-zA-Z_]\w*", args.route_factory):
        parser.error("Trusted route factory module:function required")
    database, binding = Database(Settings()), HiredBinding.from_env()
    binding.check(database, Role.FRAUD, binding.workload_id, datetime.now(UTC))
    module, name = args.route_factory.split(":")
    route = getattr(importlib.import_module(module), name)()
    if getattr(route, "workloads", {}).get(Role.FRAUD.value) != binding.workload_id or not getattr(
        route, "hired_instance_ids", {}
    ).get(Role.FRAUD.value):
        raise CaseError("hired_route_unverified", 503)
    processor = AuthorityProcessor(
        AgentAuthority(
            database, workloads={Role.FRAUD: binding.workload_id}, operations_owner=args.operator_id
        )
    )
    service = FraudCollaborationService(database, binding)
    logger = logging.getLogger("filewize.colleague")
    while True:
        try:
            outcome = service.run_once(processor, route)
            logger.info("colleague_dispatch outcome=%s", outcome)
        except (OperationalError, AzureError):
            logger.error("colleague_dispatch_unavailable")
            if not args.watch:
                raise
        if not args.watch:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
