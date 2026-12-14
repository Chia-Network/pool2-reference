from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from chia.pools.plotnft_drivers import RewardPuzzle
from chia.protocols.pool_protocol import PoolErrorCode

from chia_pool._tests.farmer.conftest import PoolFarmerEnvironment, wait_for
from chia_pool._tests.farmer.helpers import (
    POOL_PROTOCOL_VERSION,
    FarmingPlotNFT,
    add_pool_plot,
    create_plotnft,
    farmer_pool_state,
    feed_signage_point,
    feed_signage_points_until,
    feed_signage_points_until_partials,
    free_signage_point_indexes,
    register_plotnft_with_farmer,
    register_with_pool,
    remove_signage_point,
    signage_point_hash,
)

# One pool wallet and one farmer wallet. (`trusted` and `reuse_puzhash` only change wallet behavior, which these tests
# don't care about, so one combination is enough.)
WALLET_ENVIRONMENTS = [{"num_environments": 2, "blocks_needed": [1, 1], "trusted": True, "reuse_puzhash": False}]

pytestmark = [
    pytest.mark.parametrize("wallet_environments", WALLET_ENVIRONMENTS, indirect=True),
    pytest.mark.anyio,
]


PARTIAL_BATCH = 2


@dataclass(frozen=True, kw_only=True)
class Farming:
    env: PoolFarmerEnvironment
    plotnft: FarmingPlotNFT


@pytest.fixture
async def farming(pool_farmer_env: PoolFarmerEnvironment) -> Farming:
    """A farmer with a plot bound to a PlotNFT of the test pool, that has registered itself with the pool."""
    plotnft = await create_plotnft(pool_farmer_env)
    await add_pool_plot(pool_farmer_env, plotnft)
    register_plotnft_with_farmer(pool_farmer_env, plotnft)
    await register_with_pool(pool_farmer_env, plotnft)
    return Farming(env=pool_farmer_env, plotnft=plotnft)


def error_codes(farming: Farming) -> list[int]:
    return [error["error_code"] for _, error in farmer_pool_state(farming.env, farming.plotnft)["pool_errors_24h"]]


async def test_farmer_registers_itself(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    farmer = env.farmer_service._node
    state = farmer_pool_state(env, plotnft)

    record = await env.service.store.get_farmer(launcher_id=plotnft.launcher_id)
    assert record["version"] == POOL_PROTOCOL_VERSION
    assert record["authentication_public_key"] == plotnft.owner_public_key
    assert record["payout_instructions"] == state["pool_config"].payout_instructions
    assert record["difficulty"] == env.service.config["default_difficulty"]

    # What the farmer learned from GET /pool_info and GET /farmer
    assert state["authentication_token_timeout"] == 1
    assert state["current_difficulty"] == env.service.config["default_difficulty"]
    assert plotnft.launcher_id in farmer.authentication_tokens
    # The only thing that went wrong is the (expected) "who are you?" the first time the farmer asked for a token
    assert set(error_codes(farming)) == {PoolErrorCode.FARMER_NOT_KNOWN.value}


async def test_partials_are_accepted_stored_and_confirmed(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    service = env.service
    state = farmer_pool_state(env, plotnft)

    signage_points = await feed_signage_points_until_partials(env, plotnft, partials=3, tick_seconds=1)

    # Partials can still be in flight (the pool stores a partial before the farmer hears back), so let them land
    async def farmer_and_pool_agree() -> bool:
        stored = (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"]
        return len(stored) == state["valid_partials_since_start"]

    await asyncio.sleep(1)
    await wait_for(farmer_and_pool_agree, within_seconds=10)
    valid_partials = state["valid_partials_since_start"]
    sp_hashes = {sp.cc_vdf.output.get_hash() for sp in signage_points if sp.cc_vdf is not None}

    # The farmer's view: everything it submitted was accepted
    assert state["invalid_partials_since_start"] == 0
    assert state["stale_partials_since_start"] == 0
    assert state["insufficient_partials_since_start"] == 0
    assert state["missing_partials_since_start"] == 0
    assert set(error_codes(farming)) == {PoolErrorCode.FARMER_NOT_KNOWN.value}

    # The pool's view: the same partials, waiting to be confirmed
    unconfirmed = (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"]
    assert len(unconfirmed) == valid_partials
    assert (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=True))["partials"] == []
    assert len({partial.pos_hash for partial in unconfirmed}) == len(unconfirmed)
    for partial in unconfirmed:
        assert partial.challenge_hash in sp_hashes
        assert partial.end_of_sub_slot is False
        assert partial.pool_contract_puzzle_hash == RewardPuzzle(singleton_id=plotnft.launcher_id).puzzle_hash()
        assert partial.difficulty == service.config["default_difficulty"]

    # Not buried deep enough yet: nothing is confirmed and nothing is lost
    await service.confirm_partials()
    assert len((await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=True))["partials"]) == 0
    assert len((await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"]) == len(
        unconfirmed
    )

    # After the confirmation delay, the signage points are still known to the full node, so they all confirm
    env.clock.advance(service.config["partial_confirmation_delay"] + 100)
    await service.confirm_partials()
    confirmed = (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=True))["partials"]
    assert {partial.pos_hash for partial in confirmed} == {partial.pos_hash for partial in unconfirmed}
    assert (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"] == []


@pytest.mark.parametrize("evict_from_cache", [False, True], ids=["reverted", "evicted_from_cache"])
async def test_partials_for_missing_signage_points_are_dropped(farming: Farming, *, evict_from_cache: bool) -> None:
    env, plotnft = farming.env, farming.plotnft
    service = env.service

    signage_points = await feed_signage_points_until_partials(env, plotnft, partials=PARTIAL_BATCH)
    assert (
        len((await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"])
        >= PARTIAL_BATCH
    )
    sp_hash = signage_point_hash(signage_points[0])
    before = await service.full_node.get_recent_signage_point(signage_point_hash=sp_hash)
    assert (before["exists"], before["reverted"]) == (True, False)

    # The full node forgets the signage points, so the partials can't be confirmed. Either like after a reorg that
    # removed them: the full node keeps them in its cache of recent signage points (that's how it can tell that they
    # were reverted), but they aren't part of the current chain anymore. Or the cache itself no longer has them.
    for signage_point in signage_points:
        remove_signage_point(env, signage_point, evict_from_cache=evict_from_cache)
    response = await service.full_node.get_recent_signage_point(signage_point_hash=sp_hash)
    assert (response["exists"], response["reverted"]) == (not evict_from_cache, not evict_from_cache)
    env.clock.advance(service.config["partial_confirmation_delay"] + 100)
    await service.confirm_partials()
    assert (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"] == []
    assert (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=True))["partials"] == []


async def test_late_partials_are_rejected(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    state = farmer_pool_state(env, plotnft)

    # Signage points that the full node saw longer ago than `partial_time_limit`
    too_old = env.service.config["partial_time_limit"] + 60
    await feed_signage_points_until(
        env,
        plotnft,
        lambda: state["stale_partials_since_start"] > 0,
        description="late partial",
        age_seconds=too_old,
    )
    assert state["valid_partials_since_start"] == 0
    assert PoolErrorCode.TOO_LATE.value in error_codes(farming)
    assert (await env.service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"] == []


async def test_difficulty_adjusts_from_confirmed_partials(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    service = env.service
    state = farmer_pool_state(env, plotnft)
    starting_difficulty = state["current_difficulty"]

    # A first batch of partials, from at least two different points in time (one signage point can yield several
    # partials). Nothing is confirmed yet, so the pool has nothing to adjust from.
    async def partial_timestamps() -> set[int]:
        partials = (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"]
        return {partial.timestamp for partial in partials}

    while len(await partial_timestamps()) < PARTIAL_BATCH:
        partials_so_far = state["valid_partials_since_start"]
        await feed_signage_points_until_partials(env, plotnft, partials=partials_so_far + 1, tick_seconds=2)
    assert state["current_difficulty"] == starting_difficulty
    assert (await service.store.get_farmer(launcher_id=plotnft.launcher_id))["difficulty"] == starting_difficulty

    # Once those are confirmed, the pool knows how fast the farmer finds partials. Set the targets so that the pool
    # looks at exactly these partials and the farmer is twice as fast as wanted (difficulty = current * time_target /
    # time_taken): the next accepted partial comes back with a doubled difficulty. (Doubling, rather than something
    # huge, keeps partials easy enough to find.)
    env.clock.advance(service.config["partial_confirmation_delay"] + 100)
    await service.confirm_partials()
    confirmed = (await service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=True))["partials"]
    assert len(confirmed) >= PARTIAL_BATCH
    time_taken = max(partial.timestamp for partial in confirmed) - min(partial.timestamp for partial in confirmed)
    assert time_taken > 0
    service.config["number_of_partials_target"] = len(confirmed)
    service.config["time_target"] = 2 * time_taken
    partials_before = state["valid_partials_since_start"]
    await feed_signage_points_until_partials(env, plotnft, partials=partials_before + 1)

    new_difficulty = (await service.store.get_farmer(launcher_id=plotnft.launcher_id))["difficulty"]
    assert new_difficulty == 2 * starting_difficulty
    # ... and the farmer follows what the pool told it in the response to POST /partial
    assert state["current_difficulty"] == new_difficulty


async def test_farmer_recovers_from_expired_authentication_token(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    state = farmer_pool_state(env, plotnft)
    farmer = env.farmer_service._node

    first_token = farmer.authentication_tokens[plotnft.launcher_id]
    assert first_token is not None
    await feed_signage_points_until_partials(env, plotnft, partials=1)

    # Time passes beyond the token's lifetime (1 minute), so the farmer has to log in again to submit more partials
    env.clock.advance(120)
    await feed_signage_points_until_partials(env, plotnft, partials=state["valid_partials_since_start"] + 1)

    new_token = farmer.authentication_tokens[plotnft.launcher_id]
    assert new_token is not None
    assert new_token[0] != first_token[0]
    assert new_token[1] > first_token[1]
    assert state["invalid_partials_since_start"] == 0
    assert set(error_codes(farming)) == {PoolErrorCode.FARMER_NOT_KNOWN.value}


async def test_farming_continues_when_the_sub_slot_is_full(farming: Farming) -> None:
    env, plotnft = farming.env, farming.plotnft
    state = farmer_pool_state(env, plotnft)

    # Fill every signage point slot of the sub slot with signage points that are too old to produce valid partials
    too_old = env.service.config["partial_time_limit"] + 60
    for _ in free_signage_point_indexes(env):
        await feed_signage_point(env, age_seconds=too_old)
    assert free_signage_point_indexes(env) == []

    # The unused signage points are dropped to make room for new ones, and the farmer goes on to find a valid partial
    signage_points = await feed_signage_points_until_partials(env, plotnft, partials=1)
    assert state["valid_partials_since_start"] >= 1
    partials = (await env.service.store.get_partials(launcher_id=plotnft.launcher_id, confirmed=False))["partials"]
    assert {partial.challenge_hash for partial in partials} <= {signage_point_hash(sp) for sp in signage_points}
