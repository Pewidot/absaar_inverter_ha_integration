"""Local mode only talks to its own datalogger and only writes what was set."""

import asyncio
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.absaar.const import DOMAIN
from custom_components.absaar.local import (
    DATA_LEN,
    LOGIN_LEN,
    MAGIC,
    AbsaarLocalHub,
)

SERIAL = "TEST000001"


def frame(sub: int, serial: str, length: int) -> bytes:
    """Build a datalogger frame with the given serial."""
    body = bytes([0x01, sub]) + serial.encode().ljust(10, b"\x00")
    body = body.ljust(length - 6, b"\x00")
    return MAGIC + b"\x00\x01" + struct.pack(">H", len(body)) + body


def login(serial: str = SERIAL) -> bytes:
    return frame(0x01, serial, LOGIN_LEN)


async def connect(hub: AbsaarLocalHub, peer_ip: str, *frames: bytes) -> MagicMock:
    """Run one datalogger connection that sends the frames and hangs up."""
    reader = asyncio.StreamReader()
    for data in frames:
        reader.feed_data(data)
    reader.feed_eof()
    writer = MagicMock()
    writer.get_extra_info.return_value = (peer_ip, 40000)
    writer.drain = AsyncMock()
    await hub._handle_client(reader, writer)
    return writer


@pytest.fixture
def local_entry(hass):
    def make(**data):
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={"connection_type": "local", "port": 15444, **data},
            unique_id="local_15444",
        )
        entry.add_to_hass(hass)
        return entry

    return make


@pytest.fixture(autouse=True)
def no_listener():
    """Don't open the TCP port, also not when an entry reloads."""
    with patch("custom_components.absaar.AbsaarLocalHub.async_start", new=AsyncMock()):
        yield


async def setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.hub


async def test_first_datalogger_is_remembered_and_others_refused(
    hass, local_entry, caplog
):
    entry = local_entry(serial=SERIAL)
    hub = await setup(hass, entry)
    writer = await connect(hub, "192.168.1.50", login())
    writer.write.assert_called()  # answered with a query
    await hass.async_block_till_done()
    assert entry.data["datalogger_ip"] == "192.168.1.50"

    hub = entry.runtime_data.hub
    writer = await connect(hub, "192.168.1.66", login())
    writer.write.assert_not_called()
    writer.close.assert_called()
    assert "Refused connection from 192.168.1.66" in caplog.text


async def test_set_address_and_web_address_are_accepted(hass, local_entry):
    entry = local_entry(
        serial=SERIAL,
        datalogger_ip="192.168.1.50",
        datalogger_url="http://192.168.1.51",
    )
    hub = await setup(hass, entry)
    for peer, allowed in (
        ("192.168.1.50", True),
        ("192.168.1.51", True),
        ("192.168.1.52", False),
    ):
        writer = await connect(hub, peer, login())
        assert writer.write.called is allowed, peer
    assert entry.data["datalogger_ip"] == "192.168.1.50"


async def test_other_serial_is_refused_and_ids_stay(hass, local_entry, caplog):
    entry = local_entry(serial=SERIAL, datalogger_ip="192.168.1.50")
    hub = await setup(hass, entry)
    writer = await connect(hub, "192.168.1.50", frame(0x02, "OTHER00001", DATA_LEN))
    writer.write.assert_not_called()
    assert hub.data == {}
    assert entry.data["serial"] == SERIAL
    assert "reports inverter serial OTHER00001" in caplog.text
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_ac_power")


async def test_serial_is_learned_once(hass, local_entry):
    entry = local_entry()
    hub = await setup(hass, entry)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_ac_power")
    await connect(hub, "192.168.1.50", login())
    await hass.async_block_till_done()
    assert entry.data["serial"] == SERIAL
    assert entry.data["datalogger_ip"] == "192.168.1.50"
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_ac_power")
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_ac_power"
    )


async def test_status_sensor_is_translated_enum(hass, local_entry):
    entry = local_entry(serial=SERIAL)
    await setup(hass, entry)
    registry = er.async_get(hass)
    status = registry.async_get(
        registry.async_get_entity_id("sensor", DOMAIN, f"{SERIAL}_status")
    )
    state = hass.states.get(status.entity_id)
    assert state.state == "offline"
    assert state.attributes["options"] == ["online", "offline"]
    assert "last_seen" not in state.attributes


def settings_page(ip: str, **changes: str | None) -> MagicMock:
    """Settings page in TCP client mode; a value of None leaves it out."""
    values = {"ip": ip, "port": "15444", "to": "120", "pro": "TCP", "cs": "CLIENT"}
    values.update(changes)
    page = MagicMock(status_code=200)
    page.text = "".join(
        f'var net_setting_{key} = "{value}";\n'
        for key, value in values.items()
        if value is not None
    )
    return page


def keeper(hass, listener_ip: str) -> AbsaarLocalHub:
    return AbsaarLocalHub(
        hass,
        "entry",
        port=15444,
        serial=SERIAL,
        poll_delay=5,
        datalogger_url="http://192.168.1.50",
        datalogger_username="admin",
        datalogger_password="admin",
        listener_ip=listener_ip,
        ip_check_interval=300,
    )


@pytest.fixture
def web():
    with (
        patch("custom_components.absaar.local.requests") as requests,
        patch("custom_components.absaar.local.time") as clock,
        patch.object(
            AbsaarLocalHub, "_detect_listener_ip", return_value="192.168.1.10"
        ),
    ):
        clock.monotonic.return_value = 1000.0
        yield requests


async def test_keeper_writes_nothing_without_a_set_address(hass, web, caplog):
    web.get.return_value = settings_page("47.0.0.1")
    await hass.async_add_executor_job(keeper(hass, "")._check_datalogger_target)
    web.post.assert_not_called()
    assert "set the Home Assistant IP for the datalogger" in caplog.text


async def test_keeper_leaves_a_correct_destination_alone(hass, web):
    web.get.return_value = settings_page("192.168.1.10")
    await hass.async_add_executor_job(
        keeper(hass, "192.168.1.10")._check_datalogger_target
    )
    web.post.assert_not_called()


async def test_keeper_repoints_and_keeps_the_timeout(hass, web):
    web.get.return_value = settings_page("47.0.0.1")
    web.post.return_value = MagicMock(status_code=200)
    await hass.async_add_executor_job(
        keeper(hass, "192.168.1.10")._check_datalogger_target
    )
    save, restart = web.post.call_args_list
    assert save.kwargs["data"] == {
        "net_setting_pro": "TCP",
        "net_setting_cs": "CLIENT",
        "net_setting_pro_sel": "TCPCLIENT",
        "net_setting_port": "15444",
        "net_setting_ip": "192.168.1.10",
        "net_setting_to": "120",
    }
    assert restart.kwargs["data"] == {"HF_PROCESS_CMD": "RESTART"}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"to": None}, "does not show the connection timeout"),
        ({"to": ""}, "does not show the connection timeout"),
        ({"pro": None, "cs": None}, "protocol, client/server mode"),
        ({"pro": "UDP"}, "shows UDP CLIENT instead of TCP client"),
        ({"cs": "SERVER"}, "shows TCP SERVER instead of TCP client"),
    ],
)
async def test_keeper_writes_only_what_it_read(hass, web, caplog, changes, reason):
    web.get.return_value = settings_page("47.0.0.1", **changes)
    hub = keeper(hass, "192.168.1.10")
    await hass.async_add_executor_job(hub._check_datalogger_target)
    await hass.async_add_executor_job(hub._check_datalogger_target)
    web.post.assert_not_called()
    assert caplog.text.count(reason) == 1
    assert "nothing written, no restart" in caplog.text


async def test_keeper_does_not_restart_when_saving_failed(hass, web):
    web.get.return_value = settings_page("47.0.0.1")
    web.post.return_value = MagicMock(status_code=500)
    await hass.async_add_executor_job(
        keeper(hass, "192.168.1.10")._check_datalogger_target
    )
    assert web.post.call_count == 1


async def test_setup_offers_own_ip_and_checks_addresses(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )
    listener = next(
        key for key in result["data_schema"].schema if key.schema == "listener_ip"
    )
    assert listener.description["suggested_value"] == "10.10.10.10"
    with patch(
        "custom_components.absaar.config_flow._port_is_free",
        new=AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"port": 15444, "datalogger_ip": "not-an-ip"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"datalogger_ip": "invalid_ip"}


async def test_cloud_entry_has_no_configure_button(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"connection_type": "cloud", "username": "u", "password": "p"},
    )
    entry.add_to_hass(hass)
    assert not entry.supports_options
    local = MockConfigEntry(domain=DOMAIN, data={"connection_type": "local"})
    local.add_to_hass(hass)
    assert local.supports_options


async def test_options_set_and_clear_addresses(hass, local_entry):
    entry = local_entry(
        serial=SERIAL,
        datalogger_ip="192.168.1.50",
        datalogger_url="http://192.168.1.50",
        listener_ip="192.168.1.10",
    )
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    suggested = {
        key.schema: key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested["datalogger_ip"] == "192.168.1.50"
    assert suggested["datalogger_url"] == "http://192.168.1.50"

    # Cleared fields are left out by the frontend
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"listener_ip": "192.168.1.11"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "datalogger_ip" not in entry.data
    assert entry.options["datalogger_url"] == ""
    assert entry.options["listener_ip"] == "192.168.1.11"
    hub = entry.runtime_data.hub
    assert hub._datalogger_ip == ""
    assert hub._datalogger_url == ""
