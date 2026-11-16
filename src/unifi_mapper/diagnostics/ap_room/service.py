"""The public AP audit facade and thin CLI/MCP composition binding."""

import anyio
from pydantic import ValidationError
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.diagnostics.ap_room.assembly import build_report
from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
from unifi_mapper.diagnostics.ap_room.collector import AuditCollector
from unifi_mapper.diagnostics.ap_room.ports import (
    AuditClock,
    CapabilityCatalogue,
    ControllerReadPort,
)
from unifi_mapper.diagnostics.ap_room.read_adapter import GuardedControllerReader, SystemAuditClock
from unifi_mapper.diagnostics.ap_room.render import finalize_report
from unifi_mapper.diagnostics.ap_room.report import APRoomReport
from unifi_mapper.diagnostics.ap_room.request import (
    AuditPolicy,
    AuditRequest,
    InstallationIntent,
    Money,
    PriceQuote,
)


class APRoomAuditor:
    """Collect once and evaluate immutable evidence through one public interface."""

    def __init__(
        self,
        reader: ControllerReadPort | None = None,
        clock: AuditClock | None = None,
        catalogue: CapabilityCatalogue | None = None,
        policy: AuditPolicy | None = None,
    ):
        """Accept testable substitutes only at real I/O and catalogue boundaries."""
        self.clock = clock or SystemAuditClock()
        self.policy = policy or AuditPolicy()
        self.reader = reader or GuardedControllerReader(
            self.clock, self.policy.request_timeout_seconds
        )
        self.catalogue = catalogue or BundledCatalogue()

    async def run(self, request: AuditRequest) -> APRoomReport:
        """Return a snapshot or sampled audit; never alter controller state."""
        budget = self.policy.budget_seconds(request)
        outer = anyio.current_effective_deadline() - anyio.current_time()
        allowance = min(budget, outer) - self.policy.finalization_seconds
        if allowance <= 0 or (request.sample_seconds and allowance < request.sample_seconds + 15):
            raise ToolError(
                message='The available deadline cannot fit the requested audit',
                error_code=ErrorCodes.TIMEOUT,
            )
        collector = AuditCollector(self.reader, self.clock, self.policy)
        deadline = self.clock.monotonic() + allowance
        try:
            with anyio.fail_after(allowance):
                evidence = await collector.collect(request, deadline)
        except TimeoutError:
            if collector.accepted is None:
                raise ToolError(
                    message='Audit deadline expired before an inventory was obtained',
                    error_code=ErrorCodes.TIMEOUT,
                ) from None
            evidence = collector.accepted.model_copy(update={'execution': 'deadline'})
        except ReadOnlyViolation as error:
            raise ToolError(
                message='An attempted controller write was refused',
                error_code=ErrorCodes.READ_ONLY_VIOLATION,
            ) from error
        return finalize_report(build_report(evidence, self.catalogue, self.policy), self.policy)


def default_auditor() -> APRoomAuditor:
    """Construct the production facade without performing I/O."""
    return APRoomAuditor()


async def audit_ap_room(
    ap: str,
    history_hours: int = 24,
    sample_seconds: int = 0,
    compare_model: str | None = None,
    include_clients: list[str] | None = None,
    price_quote: PriceQuote | None = None,
    budget: Money | None = None,
    installation: InstallationIntent | None = None,
) -> APRoomReport:
    """Audit an exact AP with optional interval sampling and upgrade comparison.

    Read-only. Sampling waits once; source gaps and history limits remain explicit.
    No files, controller settings, client associations or active tests are changed.
    """
    try:
        request = AuditRequest(
            ap=ap,
            history_hours=history_hours,
            sample_seconds=sample_seconds,
            compare_model=compare_model,
            include_clients=tuple(include_clients or ()),
            price_quote=price_quote,
            budget=budget,
            installation=installation,
        )
    except ValidationError as error:
        message = '; '.join(item['msg'] for item in error.errors(include_input=False))
        raise ToolError(message=message, error_code='INVALID_PARAMETERS') from None
    return await default_auditor().run(request)
