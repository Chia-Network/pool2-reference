from __future__ import annotations

import pathlib
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Generic, Literal, Protocol, Self, TypedDict, TypeVar, final

from chia.protocols import pool_protocol
from chia.util.streamable import Streamable
from chia_rs.sized_bytes import bytes32

from chia_pool.api.service import Service

VersionString = str

_T_Request = TypeVar("_T_Request", bound=Streamable | None)
_T_Response = TypeVar("_T_Response", bound=Streamable | None)


@final
@dataclass(frozen=True, kw_only=True)
class APIEndpointMetadata(Generic[_T_Request, _T_Response]):
    endpoint_name: str
    request_type: Literal["GET", "PUT", "POST"]
    request: type[_T_Request]
    response: type[_T_Response]
    handler: Callable[[_T_Request, Service, Config, bytes32], Coroutine[Any, Any, _T_Response]]


class FarmerRPCError(Exception):
    code: pool_protocol.PoolErrorCode
    message: str

    def __init__(self, code: pool_protocol.PoolErrorCode, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class TaskServer(Protocol):
    @classmethod
    def create_pooling_tasks(
        cls, *, service: Service, root_path: pathlib.Path
    ) -> AbstractAsyncContextManager[None]: ...


class RPCServer(Protocol):
    @classmethod
    def create_rpc(
        cls,
        *,
        farmer_rpcs: dict[VersionString, list[APIEndpointMetadata]],
        service: Service,
        token_sk: bytes32,
        root_path: pathlib.Path,
    ) -> AbstractAsyncContextManager[Self]: ...


CONFIG_FILE_NAME = "pool_server_config.yaml"


class LoggingConfig(TypedDict):
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    log_stdout: bool
    log_syslog: bool
    log_syslog_host: str
    log_syslog_port: int
    log_filename: str
    log_maxfilesrotation: int
    log_max_bytes_rotation: int
    log_use_gzip: bool


class PoolInfoConfig(TypedDict):
    name: str
    logo_url: str
    description: str
    welcome_message: str


class WebConfig(TypedDict):
    host: str
    port: int
    ssl_cert_path: str
    ssl_key_path: str


class Config(TypedDict):
    logging: LoggingConfig
    pool_info: PoolInfoConfig
    service_loop_intervals: int
    web_config: WebConfig
    authentication_token_timeout: int
