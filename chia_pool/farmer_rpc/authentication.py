# Get the current authentication token according to "Farmer authentication" in SPECIFICATION.md
from __future__ import annotations

import datetime as dt

import jwt
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8


def create_token(*, token_sk: str, plotnft_id: bytes32, current_time: dt.datetime, expires_minutes: uint8) -> str:
    payload = {
        "sub": plotnft_id.hex(),
        "exp": current_time + dt.timedelta(minutes=expires_minutes),
        "iat": current_time,
    }
    return jwt.encode(payload, token_sk, algorithm="HS256")


def verify_token(*, token_sk: str, token: str, plotnft_id: bytes32, current_time: dt.datetime) -> bool:
    # We validate against `current_time` ourselves (the pool's clock), rather than letting PyJWT compare `exp` and `iat`
    # with the system clock. The token is signed by us, so its `iat` is trustworthy.
    decoded = jwt.decode(token, token_sk, algorithms=["HS256"], options={"verify_exp": False, "verify_iat": False})
    exp_time = dt.datetime.fromtimestamp(decoded["exp"], tz=dt.UTC)
    return bytes32.from_hexstr(decoded["sub"]) == plotnft_id and exp_time >= current_time
