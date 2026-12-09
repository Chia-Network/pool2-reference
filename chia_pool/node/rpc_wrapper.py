from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Self

from chia.full_node.full_node_rpc_client import FullNodeRpcClient
from chia.rpc.rpc_client import ResponseFailureError
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint16, uint32, uint64

from chia_pool.api.node_rpc import (
    CONFIG_FILE_NAME,
    GetBlockchainStateResponse,
    GetCoinRecordByNameResponse,
    GetCoinRecordsByPuzzleHashesResponse,
    GetConstantsResponse,
    GetPuzzleAndSolutionResponse,
    GetRecentSignagePointOrEOSResponse,
)
from chia_pool.api.rpc import Config
from chia_pool.config_loading import canonical_load_config
from chia_pool.rpc import ConfigSchema


class NodeRPC:
    client: FullNodeRpcClient
    config: Config

    @classmethod
    @asynccontextmanager
    async def create(cls, root_path: Path) -> AsyncGenerator[Self, None]:
        self = cls()
        config = canonical_load_config(
            root_path=root_path, config_filename=CONFIG_FILE_NAME, schema_validation=ConfigSchema(), config_type=Config
        )
        self.config = config
        async with FullNodeRpcClient.create_as_context(
            self_hostname=self.config["self_hostname"],
            port=uint16(self.config["rpc_port"]),
            root_path=Path(self.config["root_path"]),
            net_config=self.config["net_config"],  # ty: ignore[invalid-argument-type]
        ) as client:
            self.client = client
            yield self

    async def get_constants(self) -> GetConstantsResponse:
        return GetConstantsResponse(constants=await self.client.get_constants())

    async def get_blockchain_state(self) -> GetBlockchainStateResponse:
        dict_response = await self.client.get_blockchain_state()
        return GetBlockchainStateResponse(
            peak=uint32(dict_response["peak"].height),
            synced=dict_response["sync"]["synced"],
            previous_transaction_block_height=dict_response["peak"].prev_transaction_block_height,
        )

    async def get_coin_records_by_puzzle_hashes(
        self, *, puzzle_hashes: list[bytes32], include_spent_coins: bool, start_height: uint32
    ) -> GetCoinRecordsByPuzzleHashesResponse:
        return GetCoinRecordsByPuzzleHashesResponse(
            coin_records=await self.client.get_coin_records_by_puzzle_hashes(
                puzzle_hashes=puzzle_hashes, include_spent_coins=include_spent_coins, start_height=start_height
            )
        )

    async def get_coin_record_by_name(self, *, coin_id: bytes32) -> GetCoinRecordByNameResponse:
        return GetCoinRecordByNameResponse(coin_record=await self.client.get_coin_record_by_name(coin_id=coin_id))

    async def get_recent_signage_point(self, *, signage_point_hash: bytes32) -> GetRecentSignagePointOrEOSResponse:
        try:
            dict_response = await self.client.get_recent_signage_point_or_eos(
                sp_hash=signage_point_hash, challenge_hash=None
            )
        except ResponseFailureError:
            return GetRecentSignagePointOrEOSResponse(
                signage_point=None, eos=None, time_received=uint64(0), exists=False, reverted=False
            )
        return GetRecentSignagePointOrEOSResponse(
            signage_point=dict_response["signage_point"],
            eos=None,
            time_received=uint64(dict_response["time_received"]),
            exists=True,
            reverted=dict_response["reverted"],
        )

    async def get_recent_end_of_subslot(self, *, challenge_hash: bytes32) -> GetRecentSignagePointOrEOSResponse:
        try:
            dict_response = await self.client.get_recent_signage_point_or_eos(
                sp_hash=None, challenge_hash=challenge_hash
            )
        except ResponseFailureError:
            return GetRecentSignagePointOrEOSResponse(
                signage_point=None, eos=None, time_received=uint64(0), exists=False, reverted=False
            )
        return GetRecentSignagePointOrEOSResponse(
            signage_point=None,
            eos=dict_response["eos"],
            time_received=uint64(dict_response["time_received"]),
            exists=True,
            reverted=dict_response["reverted"],
        )

    async def get_puzzle_and_solution(self, *, coin_id: bytes32, height: uint32) -> GetPuzzleAndSolutionResponse:
        return GetPuzzleAndSolutionResponse(
            spend=await self.client.get_puzzle_and_solution(coin_id=coin_id, height=height)
        )
