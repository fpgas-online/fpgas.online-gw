"""SNMP v2c PoE port control: pethPsePortAdminEnable get/set.

This is the ONLY module that talks SNMP, and app.py only ever calls
:func:`get_admin_state` / :func:`set_admin_state` — so the library
(pysnmp, the same dependency fpgas.online-poe uses) can be swapped without
touching the API layer, and the tests mock exactly this boundary.

``poe_oid`` from gw.yaml is pethPsePortAdminEnable with the PSE group index
(``1.3.6.1.2.1.105.1.1.1.3.1``); the switch port number is appended as the
final sub-identifier. TruthValue: 1 = true (port enabled), 2 = false.
"""

from __future__ import annotations

import contextlib

ADMIN_ON = 1  # TruthValue true(1)
ADMIN_OFF = 2  # TruthValue false(2)
SNMP_TIMEOUT_S = 2
SNMP_RETRIES = 1


class PoeError(RuntimeError):
    """SNMP conversation with the switch failed."""


def _state_name(value: int) -> str:
    return {ADMIN_ON: "on", ADMIN_OFF: "off"}.get(value, f"unknown({value})")


async def _cmd(host: str, community: str, oid: str, set_value: int | None = None) -> int:
    # pysnmp imported lazily: this is the isolation boundary (and keeps the
    # rest of the service importable if the SNMP dependency misbehaves).
    from pysnmp.hlapi.v3arch.asyncio import (
        CommunityData,
        ContextData,
        ObjectIdentity,
        ObjectType,
        SnmpEngine,
        UdpTransportTarget,
        get_cmd,
        set_cmd,
    )
    from pysnmp.proto.rfc1902 import Integer

    engine = SnmpEngine()
    try:
        target = await UdpTransportTarget.create((host, 161), timeout=SNMP_TIMEOUT_S, retries=SNMP_RETRIES)
        auth = CommunityData(community, mpModel=1)  # v2c
        if set_value is None:
            args = (ObjectType(ObjectIdentity(oid)),)
            err_ind, err_status, _err_index, var_binds = await get_cmd(engine, auth, target, ContextData(), *args)
        else:
            args = (ObjectType(ObjectIdentity(oid), Integer(set_value)),)
            err_ind, err_status, _err_index, var_binds = await set_cmd(engine, auth, target, ContextData(), *args)
        if err_ind:
            raise PoeError(f"{host}: {err_ind}")
        if err_status:
            raise PoeError(f"{host}: {err_status.prettyPrint()}")
        try:
            return int(var_binds[0][1])
        except (IndexError, TypeError, ValueError) as exc:
            raise PoeError(f"{host}: unexpected SNMP response for {oid}") from exc
    finally:
        with contextlib.suppress(Exception):
            engine.close_dispatcher()


async def get_admin_state(host: str, community: str, poe_oid: str, port: int) -> str:
    """Return the port's admin state: "on" or "off"."""
    value = await _cmd(host, community, f"{poe_oid}.{port}")
    return _state_name(value)


async def set_admin_state(host: str, community: str, poe_oid: str, port: int, on: bool) -> str:
    """Set the port's admin state; returns the state the switch echoed back."""
    value = await _cmd(host, community, f"{poe_oid}.{port}", ADMIN_ON if on else ADMIN_OFF)
    return _state_name(value)
