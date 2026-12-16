from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from chia.consensus.pot_iterations import calculate_sp_iters
from chia.consensus.signage_point import SignagePoint
from chia.pools.plotnft_drivers import RewardPuzzle
from chia.pools.pool_config import PoolingShareState
from chia.pools.pool_wallet_info import NewPoolWalletInitialTargetState, PoolSingletonState
from chia.protocols import full_node_protocol
from chia.types.blockchain_format.classgroup import ClassgroupElement
from chia.types.blockchain_format.program import Program
from chia.types.blockchain_format.vdf import VDFInfo, VDFProof
from chia.wallet.plotnft_wallet.plotnft_wallet import PlotNFT2Wallet
from chia.wallet.wallet_request_types import CreateNewWallet, CreateNewWalletType, WalletCreationMode
from chia_rs import G1Element, PrivateKey
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32

from chia_pool._tests.farmer.conftest import PoolFarmerEnvironment, wait_for

POOL_PROTOCOL_VERSION = 2
MAX_SIGNAGE_POINTS_PER_BATCH = 500
# A signage point goes full node -> farmer -> harvester -> farmer -> pool (HTTPS) -> farmer
SIGNAGE_POINT_ROUND_TRIP_SECONDS = 0.4


@dataclass(frozen=True, kw_only=True)
class FarmingPlotNFT:
    wallet: PlotNFT2Wallet
    launcher_id: bytes32
    p2_singleton_puzzle_hash: bytes32
    owner_public_key: G1Element
    master_sk: PrivateKey


async def create_plotnft(env: PoolFarmerEnvironment, *, wallet_index: int = 1) -> FarmingPlotNFT:
    """
    Creates a PlotNFT (v2) in the wallet at `wallet_index` that joins the test pool, and waits for it to confirm.
    """
    wallet_env = env.wallet_envs.environments[wallet_index]
    known_wallets = {w.id() for w in wallet_env.wallet_state_manager.wallets.values()}
    await wallet_env.rpc_client.create_new_wallet(
        request=CreateNewWallet(
            wallet_type=CreateNewWalletType.POOL_WALLET,
            mode=WalletCreationMode.NEW,
            initial_target_state=NewPoolWalletInitialTargetState(
                state=PoolSingletonState.FARMING_TO_POOL.name,
                target_puzzle_hash=bytes32.from_hexstr(env.service.config["pool_identity"]["pool_claim_hash"]),
                pool_url=env.pool_url,
                relative_lock_height=uint32(env.service.config["pool_identity"]["relative_lock_height"]),
                pool_memoization=Program.fromhex(env.service.config["pool_identity"]["pool_memoization"]),
            ),
            plotnft_version=uint8(2),
            push=True,
        ),
        tx_config=env.wallet_envs.tx_config,
    )
    await env.wallet_envs.full_node.wait_for_wallet_synced(wallet_node=wallet_env.node)
    await env.wallet_envs.full_node.process_all_wallet_transactions(wallet=wallet_env.xch_wallet)
    await env.wallet_envs.full_node.farm_blocks_to_puzzlehash(
        count=env.service.config["confirmation_security_threshold"] + 1, guarantee_transaction_blocks=True
    )
    await env.wallet_envs.full_node.wait_for_wallet_synced(wallet_node=wallet_env.node)

    def find_new_wallet() -> PlotNFT2Wallet | None:
        return next(
            (
                wallet
                for wallet in wallet_env.wallet_state_manager.wallets.values()
                if isinstance(wallet, PlotNFT2Wallet) and wallet.id() not in known_wallets
            ),
            None,
        )

    def new_wallet_exists() -> bool:
        return find_new_wallet() is not None

    await wait_for(new_wallet_exists, within_seconds=20)
    plotnft_wallet = find_new_wallet()
    assert plotnft_wallet is not None
    plotnft = await plotnft_wallet.get_current_plotnft()
    master_sk = wallet_env.wallet_state_manager.private_key
    assert master_sk is not None
    return FarmingPlotNFT(
        wallet=plotnft_wallet,
        launcher_id=plotnft_wallet.plotnft_id,
        p2_singleton_puzzle_hash=plotnft_wallet.p2_singleton_puzzle_hash,
        owner_public_key=plotnft.user_config.synthetic_pubkey,
        master_sk=master_sk,
    )


async def add_pool_plot(env: PoolFarmerEnvironment, plotnft: FarmingPlotNFT) -> None:
    """
    Creates a real plot that is bound to the PlotNFT (its pool contract puzzle hash is the PlotNFT's p2_singleton
    puzzle hash), and waits for the harvester to load it and the farmer to learn about it.
    """
    assert plotnft.p2_singleton_puzzle_hash == RewardPuzzle(singleton_id=plotnft.launcher_id).puzzle_hash()
    # Never write into the shared `bt.plot_dir` (~/.chia/test-plots): it is cached between runs and BlockTools asserts
    # that its contents match what it expects.
    plot_dir = env.tmp_path / "pool_plots"
    result = await env.bt.new_plot(
        pool_contract_puzzle_hash=plotnft.p2_singleton_puzzle_hash,
        path=plot_dir,
        tmp_dir=env.tmp_path / "pool_plots_tmp",
    )
    assert result.plot_id is not None
    await env.harvester_service._node.add_plot_directory(str(plot_dir))

    farmer = env.farmer_service._node

    def farmer_knows_plot() -> bool:
        return any(
            plot.pool_contract_puzzle_hash == plotnft.p2_singleton_puzzle_hash
            for receiver in farmer.plot_sync_receivers.values()
            for plot in receiver.plots().values()
        )

    await wait_for(farmer_knows_plot, within_seconds=30)


def register_plotnft_with_farmer(env: PoolFarmerEnvironment, plotnft: FarmingPlotNFT) -> None:
    """
    Gives the real farmer what it needs to farm the PlotNFT: the pool entry that the wallet wrote into its own
    `pooling_share_state.yaml` and the wallet's root key (to derive the PlotNFT's authentication key).
    """
    wallet_root_path = env.wallet_envs.environments[1].wallet_state_manager.root_path
    with PoolingShareState.acquire(
        root_path=wallet_root_path, p2_singleton_puzzle_hash=plotnft.p2_singleton_puzzle_hash, read_only=True
    ) as wallet_pool_state:
        assert wallet_pool_state.pool_url == env.pool_url
        assert wallet_pool_state.version == POOL_PROTOCOL_VERSION
        wallet_pool_state.add(root_path=env.farmer_root_path)
    farmer = env.farmer_service._node
    # The farmer reloads `all_root_sks` from its keychain whenever the pooling state file changes (including by the
    # `add` above), so the wallet's key has to be served by the keychain lookup and not just appended to the list.
    get_keychain_keys = farmer.get_all_private_keys

    async def get_all_private_keys_with_wallet_key() -> list[tuple[PrivateKey, bytes]]:
        return [*await get_keychain_keys(), (plotnft.master_sk, b"")]

    farmer.get_all_private_keys = get_all_private_keys_with_wallet_key
    farmer.all_root_sks = [*farmer.all_root_sks, plotnft.master_sk]


async def register_with_pool(env: PoolFarmerEnvironment, plotnft: FarmingPlotNFT) -> None:
    """
    Drives the real farmer's own pool logic (`update_pool_state`: GET /pool_info, GET /auth, POST /farmer, GET /farmer)
    so that the pool knows the farmer. The farmer also runs this periodically in the background, so its rate limits are
    forced open to not depend on whether the background task got there first.
    """
    farmer = env.farmer_service._node
    # Picks up the new pool entry
    await farmer.update_pool_state()
    state = farmer_pool_state(env, plotnft)
    state["next_pool_info_update"] = 0
    state["next_farmer_update"] = 0
    await farmer.update_pool_state()
    # Raises if the farmer isn't registered
    await env.service.store.get_farmer(launcher_id=plotnft.launcher_id)


def farmer_pool_state(env: PoolFarmerEnvironment, plotnft: FarmingPlotNFT) -> dict[str, Any]:
    """The real farmer's own bookkeeping of its relationship with the pool for this PlotNFT."""
    return env.farmer_service._node.pool_state[plotnft.p2_singleton_puzzle_hash]


_signage_point_ids = itertools.count(1)


def free_signage_point_indexes(env: PoolFarmerEnvironment) -> list[int]:
    """The indexes in the full node's current sub slot that have no signage point yet."""
    constants = env.bt.constants
    _, signage_points, _ = env.wallet_envs.full_node.full_node.full_node_store.finished_sub_slots[-1]
    return [
        index
        for index in range(1, len(signage_points) - constants.NUM_SP_INTERVALS_EXTRA)
        if signage_points[index] is None
    ]


async def feed_signage_point(env: PoolFarmerEnvironment, *, age_seconds: int = 0) -> SignagePoint:
    """
    Gives the simulator full node a new signage point, the way a timelord would, and lets the full node announce it
    to the farmer through its real `signage_point_post_processing` code.

    The simulator's chain has no real VDF (every block is infused at one iteration with a zeroed form), so a
    VDF-valid signage point can't be computed for it. The signage point is therefore inserted into the full node store
    without a proof, exactly where `FullNodeStore.new_signage_point` would have put it. Everything that consumes it
    (the farmer, the harvester, the pool's `get_recent_signage_point_or_eos` node RPC call) is real.

    The signage point is stamped as received `age_seconds` ago on the pool's clock (see `Clock`).
    """
    constants = env.bt.constants
    full_node = env.wallet_envs.full_node.full_node
    store = full_node.full_node_store

    sub_slot, signage_points, _ = store.finished_sub_slots[-1]
    cc_challenge = constants.GENESIS_CHALLENGE if sub_slot is None else sub_slot.challenge_chain.get_hash()
    rc_challenge = constants.GENESIS_CHALLENGE if sub_slot is None else sub_slot.reward_chain.get_hash()
    free_indexes = free_signage_point_indexes(env)
    assert free_indexes != [], "Out of signage points in this sub slot"
    index = free_indexes[0]

    # The output only needs to be unique, it is what identifies the signage point (its hash is the `sp_hash`). It must
    # not depend on the index, because indexes get reused (see `feed_signage_points_until_partials`).
    output = ClassgroupElement.create(
        bytes(ClassgroupElement.get_size() - 8) + next(_signage_point_ids).to_bytes(8, "big")
    )
    sp_iters = calculate_sp_iters(constants, constants.SUB_SLOT_ITERS_STARTING, uint8(index))
    cc_vdf = VDFInfo(cc_challenge, sp_iters, output)
    rc_vdf = VDFInfo(rc_challenge, sp_iters, output)
    proof = VDFProof(uint8(0), b"", normalized_to_identity=False)
    signage_point = SignagePoint(cc_vdf, proof, rc_vdf, proof)
    signage_points[index] = signage_point
    store.recent_signage_points.put(cc_vdf.output.get_hash(), (signage_point, float(env.clock.now() - age_seconds)))

    # The test chains are too short for the full node to look up the peak's infusion sub slot (it does that only past
    # `MAX_SUB_SLOT_BLOCKS`), so pass none, like it would.
    peak = full_node.blockchain.get_peak()
    assert peak is not None
    assert peak.height <= constants.MAX_SUB_SLOT_BLOCKS
    # `signage_point_post_processing` only uses the peer to avoid echoing the announcement back to it
    peer = next(iter(full_node.server.all_connections.values()))
    await full_node.signage_point_post_processing(
        full_node_protocol.RespondSignagePoint(uint8(index), cc_vdf, proof, rc_vdf, proof),
        peer,
        None,
    )
    return signage_point


def remove_signage_point(
    env: PoolFarmerEnvironment, signage_point: SignagePoint, *, evict_from_cache: bool = False
) -> None:
    """
    Makes the full node forget a signage point, like a reorg that dropped it would: it's no longer part of the current
    sub slots, but stays in `recent_signage_points` (which is how the full node's `get_recent_signage_point_or_eos`
    can tell that it was reverted). With `evict_from_cache`, it's also gone from that cache, like it would be after
    enough newer signage points.

    A reverted signage point belongs to a sub slot that is not on the chain anymore. `get_recent_signage_point_or_eos`
    works that out by looking for the signage point's reward chain challenge in the blockchain, so the cached copy is
    given one that no block has. (Fed signage points use the challenge of the current sub slot. The full node would
    find that in the blockchain and compare iterations with the simulator's blocks, which fails for their degenerate
    VDF values.)
    """
    sp_hash = signage_point_hash(signage_point)
    store = env.wallet_envs.full_node.full_node.full_node_store
    for _, signage_points, _ in store.finished_sub_slots:
        for index, candidate in enumerate(signage_points):
            if candidate is not None and signage_point_hash(candidate) == sp_hash:
                signage_points[index] = None
    if evict_from_cache:
        store.recent_signage_points.cache.pop(sp_hash)
    else:
        cached = store.recent_signage_points.get(sp_hash)
        assert cached is not None
        cached_signage_point, time_received = cached
        assert cached_signage_point.cc_vdf is not None
        assert cached_signage_point.rc_vdf is not None
        rc_vdf = VDFInfo(sp_hash, cached_signage_point.rc_vdf.number_of_iterations, cached_signage_point.rc_vdf.output)
        reverted = SignagePoint(
            cached_signage_point.cc_vdf, cached_signage_point.cc_proof, rc_vdf, cached_signage_point.rc_proof
        )
        store.recent_signage_points.put(sp_hash, (reverted, time_received))


async def feed_signage_points_until_partials(
    env: PoolFarmerEnvironment,
    plotnft: FarmingPlotNFT,
    *,
    partials: int,
    tick_seconds: int = 0,
) -> list[SignagePoint]:
    """
    Feeds signage points until the farmer has submitted (and the pool has accepted) `partials` partials in total. See
    `feed_signage_points_until`.
    """
    state = farmer_pool_state(env, plotnft)
    return await feed_signage_points_until(
        env,
        plotnft,
        lambda: state["valid_partials_since_start"] >= partials,
        description=f"{partials} valid partials",
        tick_seconds=tick_seconds,
    )


async def feed_signage_points_until(
    env: PoolFarmerEnvironment,
    plotnft: FarmingPlotNFT,
    done: Callable[[], bool],
    *,
    description: str,
    age_seconds: int = 0,
    tick_seconds: int = 0,
) -> list[SignagePoint]:
    """
    Feeds signage points one at a time (see `feed_signage_point`) until `done()`. Not every signage point yields a
    proof for the plot, so it's not known up front how many are needed. The pool's clock moves on by `tick_seconds`
    after every signage point.

    A sub slot only has room for a limited number of signage points, so when it is full, the ones that didn't lead to
    a partial are dropped to make room. The returned list only contains the signage points that are still around.
    """
    fed: list[SignagePoint] = []
    for _ in range(MAX_SIGNAGE_POINTS_PER_BATCH):
        if done():
            # One signage point can yield several proofs, so let the rest of its partials land too
            await asyncio.sleep(SIGNAGE_POINT_ROUND_TRIP_SECONDS * 3)
            return fed
        if free_signage_point_indexes(env) == []:
            fed = await _drop_signage_points_without_partials(env, plotnft, fed)
        fed.append(await feed_signage_point(env, age_seconds=age_seconds))
        await asyncio.sleep(SIGNAGE_POINT_ROUND_TRIP_SECONDS)
        env.clock.advance(tick_seconds)
    raise AssertionError(f"No {description} after {MAX_SIGNAGE_POINTS_PER_BATCH} signage points")  # pragma: no cover


async def _drop_signage_points_without_partials(
    env: PoolFarmerEnvironment, plotnft: FarmingPlotNFT, signage_points: list[SignagePoint]
) -> list[SignagePoint]:
    # Let partials that are still on their way to the pool arrive first
    await asyncio.sleep(2)
    used = {
        partial.challenge_hash
        for confirmed in (False, True)
        for partial in (await env.service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=confirmed))[
            "partials"
        ]
    }
    _, current_signage_points, _ = env.wallet_envs.full_node.full_node.full_node_store.finished_sub_slots[-1]
    for index, signage_point in enumerate(current_signage_points):
        if signage_point is not None and signage_point_hash(signage_point) not in used:
            current_signage_points[index] = None
    assert free_signage_point_indexes(env) != [], "Every signage point in the sub slot has a partial"
    return [signage_point for signage_point in signage_points if signage_point_hash(signage_point) in used]


def signage_point_hash(signage_point: SignagePoint) -> bytes32:
    assert signage_point.cc_vdf is not None
    return signage_point.cc_vdf.output.get_hash()
