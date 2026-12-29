"""Pinned addresses of the guardian calls, one block per mode, in the shape of the portal's ``/api/v1/config``.

``core``: the contract that holds the manual price proposals and takes ``cancelManualPrice``.
``lens``: the contract that serves ``pendingManualPrice``; on the Test venue it is ``core``.
``printLens``: the contract that serves ``latestPriceOf``, the CRX last print of a spot feed.
``roles``: the guardian role contract a cancel goes through, or None while the mode takes no cancel.
``roleKey``: the role, ``bytes32("VETO")``.
``startBlock``: the first block the log reads scan.
A zero address is a placeholder: the mode refuses each call until a release fills it.
"""

from __future__ import annotations

ZERO = "0x" + "00" * 20
VETO = "0x" + b"VETO".hex() + "00" * 28

CONFIG = {
    "test": {
        "chainId": 43113,
        "core": "0x9c3CC6203b57728b605F21532FBCD569920D44dE",
        "lens": "0x9c3CC6203b57728b605F21532FBCD569920D44dE",
        "printLens": "0x5e81b2b442cb441897f930d9ab038f9a540e3d30",
        "roles": "0xd4C2D9Fb37D6B3330633Cc53c429d5aC13DbBE53",
        "roleKey": VETO,
        "startBlock": 61406607,
        "rpc": "https://avalanche-fuji-c-chain-rpc.publicnode.com",
    },
    "live": {
        "chainId": 1,
        "core": "0x0d716cA9Fc2BFD8c66D2AF2fB38b56D08809A8cc",
        "lens": "0x6d2c103c0ED73703F4e69Ca87E46F93e141405E7",
        "printLens": "0x6d2c103c0ED73703F4e69Ca87E46F93e141405E7",
        "roles": "0x810e82301f0688091AFe588746062F16CD80C0ad",
        "roleKey": VETO,
        "startBlock": 26184353,
        "rpc": None,
    },
}

# feedId: the spot feed a fixing or a steward mark names. pairId: keccak256 of the pair's code, which a final price
# names. pythId: the Pyth price id, or None for a pair that CRX prices.
PAIRS = [
    {"pair": "USD/BRL", "code": "USD/BRL",
     "feedId": "0xd2db4dbf1aea74e0f666b0e8f73b9580d407f5e5cf931940b06dc633d7a95906",
     "pairId": "0x644668ae48a22c7afafcf35ff66ebf9c8af2c396ae03de0795d66bde06cdf851",
     "pythId": "0xd2db4dbf1aea74e0f666b0e8f73b9580d407f5e5cf931940b06dc633d7a95906"},
    {"pair": "USD/MXN", "code": "USD/MXN",
     "feedId": "0xe13b1c1ffb32f34e1be9545583f01ef385fde7f42ee66049d30570dc866b77ca",
     "pairId": "0x69f1670ccd0386df6e79b445190cb08f07e9d85ef8bb6ef820417312ea39752f",
     "pythId": "0xe13b1c1ffb32f34e1be9545583f01ef385fde7f42ee66049d30570dc866b77ca"},
    {"pair": "USDC/USDT", "code": "USD/UST",
     "feedId": "0x9eb7a1f7e77d1b80ad522f2c41e818e050456d0846e354d0975c1639dba85b62",
     "pairId": "0x540a8e9da7b2b71bf8b1acabf17c7c7e0151bbb6eb81cadf3b6234f3f7c47c71",
     "pythId": None},
    {"pair": "EUR/USD", "code": "EUR/USD",
     "feedId": "0xa995d00bb36a63cef7fd2c287dc105fc8f3d93779f062f09551b0af3e81ec30b",
     "pairId": "0xa9226449042e36bf6865099eec57482aa55e3ad026c315a0e4a692b776c318ca",
     "pythId": "0xa995d00bb36a63cef7fd2c287dc105fc8f3d93779f062f09551b0af3e81ec30b"},
    {"pair": "USD/INR", "code": "USD/INR",
     "feedId": "0x0ac0f9a2886fc2dd708bc66cc2cea359052ce89d324f45d95fadbc6c4fcf1809",
     "pairId": "0xb88ea9916342b79eb925490733f4ef685aae8eaf3cefa07ba7fc36396d229201",
     "pythId": "0x0ac0f9a2886fc2dd708bc66cc2cea359052ce89d324f45d95fadbc6c4fcf1809"},
    {"pair": "USD/PHP", "code": "USD/PHP",
     "feedId": "0x2bda7f268b52bfbc3f2e124c31445247647350db313caadc6771e6299e0a68c9",
     "pairId": "0x2164f56f53011ab46946e3a774e7726fcb52461efd4ef137e9bba7509b336eaf",
     "pythId": "0x2bda7f268b52bfbc3f2e124c31445247647350db313caadc6771e6299e0a68c9"},
    {"pair": "BTC/USD", "code": "BTC/USD",
     "feedId": "0xe62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43",
     "pairId": "0xee62665949c883f9e0f6f002eac32e00bd59dfe6c34e92a91c37d6a8322d6489",
     "pythId": "0xe62df6c8b4a85fe1a67db44dc12de5db330f7ac66b72dc658afedf0f4a415b43"},
]
