from __future__ import annotations

import asyncio
import inspect
import pathlib
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from unittest.mock import PropertyMock, patch

import pytest
from chia._tests.conftest import ConsensusMode
from chia._tests.environments.wallet import WalletTestFramework
from chia._tests.util.setup_nodes import setup_farmer_solver_multi_harvester  # ruff: ignore[import-private-name]
from chia.farmer.farmer_service import FarmerService
from chia.harvester.harvester_service import HarvesterService
from chia.protocols import farmer_protocol
from chia.protocols.outbound_message import Message, NodeType
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.simulator.block_tools import BlockTools
from chia_rs import ConsensusConstants
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint64

from chia_pool.api.service import Service as ServiceAPI
from chia_pool.farmer_rpc import v2
from chia_pool.server.farmer_rpc import FarmerRPCServer


async def wait_for(
    predicate: Callable[[], bool | Awaitable[bool]], *, within_seconds: float, interval: float = 0.1
) -> None:
    """Polls `predicate` (sync or async) until it is true, failing with `TimeoutError` after `within_seconds`."""
    deadline = time.monotonic() + within_seconds
    while True:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(  # pragma: no cover
                f"Condition {getattr(predicate, '__name__', predicate)} not met in {within_seconds}s"
            )
        await asyncio.sleep(interval)


class Clock:
    """
    The pool `Service.current_time` is driven by this clock: real wall time plus an adjustable offset. Real time must
    be the base because the full node stamps signage points with `time.time()` and `check_partial` compares the two.
    The offset lets a test jump past `partial_confirmation_delay` and similar without actually sleeping.
    """

    def __init__(self) -> None:
        self.offset: int = 0

    def now(self) -> uint64:
        return uint64(int(time.time()) + self.offset)

    def advance(self, seconds: int) -> None:
        self.offset += seconds


@dataclass(frozen=True, kw_only=True)
class PoolFarmerEnvironment:
    """
    A real pool (`FarmerRPCServer` + `Service` + `Store`) plus a real farmer and harvester, wired to the simulator
    full node (and its wallets) that the pool service is also talking to.
    """

    service: ServiceAPI
    clock: Clock
    wallet_envs: WalletTestFramework
    bt: BlockTools
    farmer_service: FarmerService
    harvester_service: HarvesterService
    pool_url: str
    root_path: pathlib.Path
    tmp_path: pathlib.Path

    @property
    def farmer_root_path(self) -> pathlib.Path:
        return self.farmer_service.root_path


@pytest.fixture
def blockchain_constants(consensus_mode: ConsensusMode, blockchain_constants: ConsensusConstants) -> ConsensusConstants:
    # With the plot filter turned off, every signage point gives each plot a chance at a proof instead of only a small
    # fraction of them. That keeps the number of signage points needed per partial (and so the test time) small.
    return blockchain_constants.replace(
        NUMBER_ZERO_BITS_PLOT_FILTER_V1=uint8(0),
        NUMBER_ZERO_BITS_PLOT_FILTER_V2=uint8(0),
    )


def _insecure_ssl_context(*_: object, **__: object) -> ssl.SSLContext:
    # The test pool uses a throwaway self-signed certificate. The farmer normally validates against the Mozilla CA
    # bundle, which would reject it.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@pytest.fixture
async def pool_farmer_env(
    reference_service: tuple[ServiceAPI, PropertyMock],
    server_config: None,
    wallet_envs: WalletTestFramework,
    root_path: pathlib.Path,
    tmp_path: pathlib.Path,
) -> AsyncIterator[PoolFarmerEnvironment]:
    if wallet_envs.full_node.bt.constants.PLOT_V1_PHASE_OUT_EPOCH_BITS == 0:
        # Farming v2 plots additionally needs a solver service and V2 plot filter inputs, which this harness doesn't
        # provide yet. v1 plots are still valid in every other consensus mode.
        raise pytest.skip.Exception(
            "v1 plots are fully phased out in this consensus mode and the harness only creates v1 plots",
            allow_module_level=False,
        )
    service, current_time = reference_service
    clock = Clock()
    current_time.side_effect = clock.now

    full_node_api = wallet_envs.full_node
    bt = full_node_api.bt

    async with AsyncExitStack() as stack:
        harvester_services, farmer_service, _ = await stack.enter_async_context(
            setup_farmer_solver_multi_harvester(bt, 1, tmp_path, bt.constants, start_services=True)
        )

        # In production the farmer is connected to a full node and gets signage points from it. Here, the full node's
        # broadcast of a signage point to its farmer peers is delivered straight into the real farmer's API instead of
        # over a socket.
        farmer_api = farmer_service._api
        full_node_server = full_node_api.full_node.server
        original_send_to_all = full_node_server.send_to_all

        async def send_to_all(messages: list[Message], node_type: NodeType, exclude: bytes32 | None = None) -> None:
            if node_type == NodeType.FARMER:
                for message in messages:
                    if message.type == ProtocolMessageTypes.new_signage_point.value:
                        await farmer_api.new_signage_point(farmer_protocol.NewSignagePoint.from_bytes(message.data))
                return
            await original_send_to_all(messages, node_type, exclude)

        stack.enter_context(patch.object(full_node_server, "send_to_all", new=send_to_all))
        farmer_rpc = await stack.enter_async_context(
            FarmerRPCServer.create_rpc(
                farmer_rpcs={"v2": v2.METADATA},
                service=service,
                token_sk=bytes32([7] * 32),
                root_path=root_path,
            )
        )
        port = farmer_rpc.site._server.sockets[0].getsockname()[1]  # ty: ignore[missing-attribute]

        # The farmer uses its clock to sign authentication requests and to decide when a cached token has expired, so
        # it has to see the same time as the pool.
        stack.enter_context(patch.object(farmer_service._node, "get_current_time", new=clock.now))
        stack.enter_context(patch("chia.farmer.farmer.ssl_context_for_root", new=_insecure_ssl_context))
        stack.enter_context(patch("chia.farmer.farmer_api.ssl_context_for_root", new=_insecure_ssl_context))

        yield PoolFarmerEnvironment(
            service=service,
            clock=clock,
            wallet_envs=wallet_envs,
            bt=bt,
            farmer_service=farmer_service,
            harvester_service=harvester_services[0],
            pool_url=f"https://localhost:{port}",
            root_path=root_path,
            tmp_path=tmp_path,
        )
