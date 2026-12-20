"""Canonical binding with local domain-error translation; no local agent runtime."""

from filewize_agents.authority_binding import AuthorityPort, Turn, create_binding
from filewize_agents.authority_binding import ProtectedAgentBinding as SharedProtectedAgentBinding
from filewize_agents.bindings import AgentFailure

from filewize.errors import CaseError

__all__ = ["AuthorityPort", "Turn", "ProtectedAgentBinding", "create_binding"]


class ProtectedAgentBinding(SharedProtectedAgentBinding):
    async def _call(self, name, *args):
        try:
            return await super()._call(name, *args)
        except CaseError as exc:
            raise AgentFailure(exc.code) from None
