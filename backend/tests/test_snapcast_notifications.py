# backend/tests/test_snapcast_notifications.py
"""The snapserver frame → handler table, which nothing else confronts.

What breaks when these fail: `SnapcastWebSocketService` learns that a satellite
arrived, left, or was renamed from one place only — a JSON-RPC notification read
off the snapserver control socket and routed by name through a hand-written
dispatch table in `_handle_notification`. Measured 2026-08-25, the whole
reception path ran at 0 %: every other test in the suite calls
`_handle_client_connect` / `_handle_client_disconnect` **directly**, so which
snapserver method name reaches which handler was verified by nothing. A typo in
`"Client.OnConnect"` falls through to the `Unhandled notification` arm, which is
a `logger.debug` — no red, no visible log (the operator journal carries the
level in the text, not the priority), and a speaker that never appears.

Consumers: every multiroom screen in `frontend/src/components/multiroom/`, fed
by the `multiroom` WS events the registry emits once these handlers run.

`Client.OnNameChanged` is reachable in production even though Milō never calls
`Client.SetName` itself: any other JSON-RPC client of snapserver can rename a
client, and that is what emits the notification. snapserver's control listens
on loopback only (`[http]` in `/etc/snapserver.conf`, rewritten at each start),
so that client runs on the unit; until the bind moved there it was anyone on
the LAN, through snapweb.
"""
import asyncio
import json
import logging
import pytest
from unittest.mock import AsyncMock, MagicMock

from backend.tests.conftest import drain_background_tasks
from backend.tests.snapserver_world import BUREAU, CANAPE, CLIENT_IPS, FakeSnapserver
from backend.config.constants import DEFAULT_VOLUME_DB
from backend.core.multiroom.client_registry import ClientRegistryService
from backend.core.multiroom.models import RegistryEventType
from backend.core.multiroom.websocket import SnapcastWebSocketService
from backend.core.multiroom.snapcast import SnapcastRequestError, SnapcastService

MAC = "aa:bb:cc:dd:ee:01"
IP = "192.168.1.150"
HOST = "milo-client-kitchen"


def _frame(method: str, params: dict) -> dict:
    """A snapserver notification: a method, parameters, and no id.

    The absence of `id` is what makes it a notification rather than a reply —
    `_handle_message` discriminates on exactly that.
    """
    return {"jsonrpc": "2.0", "method": method, "params": params}


def _client_params(*, name: str = "Kitchen", ip: str = IP, client_id: str = MAC) -> dict:
    return {"client": {
        "id": client_id,
        "connected": True,
        "config": {"name": name, "volume": {"percent": 100, "muted": False}},
        "host": {"name": HOST, "ip": f"::ffff:{ip}", "mac": client_id},
    }}


@pytest.fixture
async def registry():
    settings = AsyncMock()
    settings.get_setting = AsyncMock(return_value=None)
    reg = ClientRegistryService(settings_service=settings)
    await reg.initialize()
    return reg


@pytest.fixture
def snapcast():
    """Stand-in for snapserver: the only outside world this service has."""
    service = MagicMock(spec=SnapcastService)
    service.set_volume = AsyncMock(return_value=True)
    service.set_latency = AsyncMock(return_value=True)
    service.get_server_status = AsyncMock(return_value={"server": {"groups": []}})
    service.extract_clients = MagicMock(return_value=[])
    return service


@pytest.fixture
def volume_service():
    """Stand-in for VolumeService, wired so an admission sync succeeds."""
    service = MagicMock()
    service.state_store.set_client_volume = AsyncMock()
    service.state_store.get_client_volume = MagicMock(return_value=None)
    service.state_store.get_client_mute = MagicMock(return_value=False)
    service.equalizer_controller.set_equalizer_volume = AsyncMock(return_value=True)
    service.equalizer_controller.set_equalizer_mute = AsyncMock(return_value=True)
    service.broadcast_volume_state = AsyncMock()
    service.volume_config.restore_last_volume = False
    service.volume_config.startup_volume_db = DEFAULT_VOLUME_DB
    return service


def _service_on(snapcast, registry, volume_service):
    state_machine = MagicMock()
    state_machine.broadcast = AsyncMock()
    service = SnapcastWebSocketService(
        state_machine=state_machine,
        routing_service=MagicMock(),
        snapcast_service=snapcast,
    )
    service.set_registry(registry)
    service._volume_service = volume_service
    return service


@pytest.fixture
def ws_service(registry, snapcast, volume_service, no_satellite_network):
    return _service_on(snapcast, registry, volume_service)


@pytest.fixture
def on_snapserver(registry, volume_service, no_satellite_network):
    """The service on the real SnapcastService, whose control channel a given
    fake snapserver answers."""
    def wire(fake):
        snapcast = SnapcastService(host="snapserver.test")
        snapcast.set_control_channel(fake.control_channel())
        return _service_on(snapcast, registry, volume_service)

    return wire


def _offline_broadcasts(service):
    return [
        event.mac_id for call in service.state_machine.broadcast.await_args_list
        for event in call.args
        if getattr(event, "client", None) and event.client.get("online") is False
    ]


class TestNotificationDispatch:
    """One frame in, one registry effect out — for each name in the table."""

    async def test_a_connect_frame_admits_the_client(self, ws_service, registry):
        """`Client.OnConnect` is how every satellite booted after the backend arrives."""
        assert registry.get_client(MAC) is None, "the registry must start empty here"

        await ws_service._handle_message(_frame("Client.OnConnect", _client_params()))
        await drain_background_tasks()

        client = registry.get_client(MAC)
        assert client is not None, "the frame never reached _handle_client_connect"
        assert client.name == "Kitchen"
        assert client.ip == IP

    async def test_a_client_back_before_it_was_missed_is_announced_again(self, ws_service, registry):
        """A power cut closes no socket: the registry holds the client online
        until the sweep. Back before it, the client is admitted again, and
        CLIENT_CONNECTED is what drains the crossover changes queued while it
        did not answer. Unannounced, it plays on without its bass."""
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)
        await registry.set_client_online(MAC, True)
        announced = []

        async def listen(event_type, data):
            if event_type == RegistryEventType.CLIENT_CONNECTED:
                announced.append(data["mac_id"])

        registry.subscribe(listen)

        await ws_service._handle_message(_frame("Client.OnConnect", _client_params()))
        await drain_background_tasks()

        assert announced == [MAC]
        assert registry.get_client(MAC).online is True

    async def test_a_disconnect_frame_takes_the_client_offline(self, ws_service, registry):
        """Without it a speaker that is gone keeps offering controls in the UI."""
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)
        await registry.set_client_online(MAC, True)

        await ws_service._handle_message(_frame("Client.OnDisconnect", _client_params()))
        await drain_background_tasks()

        assert registry.get_client(MAC).online is False

    async def test_a_name_changed_frame_renames_the_client(self, ws_service, registry):
        """A rename done in snapserver's own web UI must land in the registry.

        It is the only handler of the four with no other caller in the suite, so
        this frame is the only thing that runs it at all.
        """
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)

        await ws_service._handle_message(
            _frame("Client.OnNameChanged", {"id": MAC, "name": "Cuisine"})
        )
        await drain_background_tasks()

        assert registry.get_client(MAC).name == "Cuisine"

    async def test_a_name_changed_frame_carrying_no_name_keeps_the_current_one(
        self, ws_service, registry
    ):
        """Clearing the name in snapweb must not blank the one the user chose.

        `register_client` preserves an existing non-empty name and cannot repair
        an emptied one, so writing "" here would be permanent.
        """
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)

        await ws_service._handle_message(
            _frame("Client.OnNameChanged", {"id": MAC, "name": ""})
        )
        await drain_background_tasks()

        assert registry.get_client(MAC).name == "Kitchen"

    async def test_a_server_update_frame_takes_a_vanished_client_offline(
        self, ws_service, registry, snapcast
    ):
        """`Server.OnUpdate` is the sweep path: absence from a status that was
        read is departure."""
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)
        await registry.set_client_online(MAC, True)

        await ws_service._handle_message(_frame("Server.OnUpdate", {}))
        await drain_background_tasks()

        snapcast.get_server_status.assert_awaited_once()
        snapcast.extract_clients.assert_called_once_with(
            snapcast.get_server_status.return_value
        )
        assert registry.get_client(MAC).online is False

    async def test_a_volume_frame_is_left_to_the_volume_path(self, ws_service, registry, caplog):
        """Volume and mute travel through VolumeService, not through here.

        They are excluded by name from the `Unhandled notification` arm, so
        moving them into the table (or out of the exclusion) would have this
        service fight the volume path for the same state.
        """
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)
        await registry.set_client_online(MAC, True)

        with caplog.at_level(logging.DEBUG, logger="backend.core.multiroom.websocket"):
            await ws_service._handle_message(_frame(
                "Client.OnVolumeChanged",
                {"id": MAC, "volume": {"percent": 12, "muted": True}},
            ))
        await drain_background_tasks()

        assert registry.get_client(MAC).online is True
        assert not [r for r in caplog.records if "Unhandled notification" in r.getMessage()]

    async def test_an_unknown_notification_is_reported_and_changes_nothing(
        self, ws_service, registry, caplog
    ):
        """The catch-all arm — the one a mistyped table entry silently falls into."""
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)

        with caplog.at_level(logging.DEBUG, logger="backend.core.multiroom.websocket"):
            await ws_service._handle_message(_frame("Stream.OnUpdate", {"id": "Multiroom"}))
        await drain_background_tasks()

        assert [r for r in caplog.records if "Unhandled notification" in r.getMessage()]
        assert registry.get_client(MAC).online is False

    async def test_a_reply_is_not_dispatched_as_a_notification(self, ws_service, registry):
        """A frame carrying an `id` is snapserver answering us, not telling us.

        `_handle_message` splits the two on the presence of `id` alone. Dropping
        that clause would replay our own request methods through the handler
        table.
        """
        await registry.register_client(MAC, "Kitchen", IP, host=HOST)
        await registry.set_client_online(MAC, True)

        await ws_service._handle_message(
            {"jsonrpc": "2.0", "id": 7, "method": "Client.OnDisconnect",
             "params": _client_params()}
        )
        await drain_background_tasks()

        assert registry.get_client(MAC).online is True

    async def test_a_frame_milo_cannot_key_does_not_drop_the_snapserver_link(
        self, ws_service, registry
    ):
        """One malformed frame must not cost the connection to snapserver.

        A remote client announcing no id makes `compute_mac_id` raise, and the
        handler does not catch it. `_handle_message` is the only thing between
        that and `_connect_and_listen`'s `async for`, whose broad except tears
        the socket down and reconnects five seconds later — so the whole fleet
        would drop out on a single bad frame.
        """
        await ws_service._handle_message(
            _frame("Client.OnConnect", _client_params(client_id=""))
        )
        await drain_background_tasks()

        assert registry.get_client("") is None

        # The service is still usable: the next good frame is admitted.
        await ws_service._handle_message(_frame("Client.OnConnect", _client_params()))
        await drain_background_tasks()

        assert registry.get_client(MAC) is not None


class TestAServerUpdateOnAStatusItCouldNotRead:
    """`Server.OnUpdate` against the real SnapcastService and a fake snapserver.

    It fires on any change in snapserver (a client added, a group, a stream or a
    name moved), and what it reconciles against is a Server.GetStatus of its own
    — the one read that can fail while the speakers play on.
    """

    async def test_a_server_update_whose_status_rpc_fails_takes_nobody_offline(
        self, on_snapserver, registry, caplog
    ):
        """A Server.GetStatus that times out says nothing about who is there.

        Measured: 29 of them in errors.log between 2026-09-17 and 2026-10-09, on a
        loaded Pi. Read as an empty client list, the first Server.OnUpdate after
        one took Canapé, Bureau and the local speaker offline on every screen,
        Milo-Mac and the iOS widget included, while they kept playing — and a
        volume move made meanwhile was stored and never sent — until the next
        sweep. And the request failure was logged at ERROR: a UI banner.
        """
        fake = FakeSnapserver(clients={CANAPE: CLIENT_IPS[CANAPE], BUREAU: CLIENT_IPS[BUREAU]})

        def time_out(method, params):
            if method == "Server.GetStatus":
                raise asyncio.TimeoutError

        fake.on_request = time_out
        service = on_snapserver(fake)
        for mac_id in (CANAPE, BUREAU):
            await registry.register_client(mac_id, mac_id, CLIENT_IPS[mac_id], host="milo-client")
            await registry.set_client_online(mac_id, True)
        service.state_machine.broadcast.reset_mock()

        with caplog.at_level(logging.WARNING):
            await service._handle_message(_frame("Server.OnUpdate", {}))
            await drain_background_tasks()

        assert ("rpc", "Server.GetStatus", {}) in fake.journal, "the status was never asked for"
        assert [registry.get_client(m).online for m in (CANAPE, BUREAU)] == [True, True]
        assert _offline_broadcasts(service) == []
        assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_one_unparseable_status_entry_does_not_take_the_fleet_offline(
        self, on_snapserver, registry
    ):
        """One connected entry with no usable id costs that entry, not the list.

        snapserver lists whatever connected to it, and a snapclient started
        without Milō's `--hostID` announces 00:00:00:00:00:00. `compute_mac_id`
        refuses that id, and the refusal used to empty the whole parse: every
        speaker went offline, and a satellite arriving in the same update was
        never admitted.
        """
        fake = FakeSnapserver(clients={
            CANAPE: CLIENT_IPS[CANAPE],
            "00:00:00:00:00:00": "192.168.1.99",
            BUREAU: CLIENT_IPS[BUREAU],
        })
        service = on_snapserver(fake)
        await registry.register_client(CANAPE, "Canapé", CLIENT_IPS[CANAPE], host="milo-client")
        await registry.set_client_online(CANAPE, True)
        service.state_machine.broadcast.reset_mock()

        await service._handle_message(_frame("Server.OnUpdate", {}))
        await drain_background_tasks()

        assert registry.get_client(CANAPE).online is True
        assert CANAPE not in _offline_broadcasts(service)
        assert registry.get_client(BUREAU) is not None, "the satellite that arrived was not admitted"


class TestOutboundRequests:
    """The requests this service sends to snapserver, for SnapcastService."""

    async def test_a_request_is_sent_as_json_rpc_with_a_fresh_id(self, ws_service):
        """The id is what pairs snapserver's answer with its request.

        Reusing one would have two answers collapse onto the same request, which
        is why it increments per send rather than per connection. A request with
        no parameters carries no params key.
        """
        sent = []

        async def send_str(payload):
            body = json.loads(payload)
            sent.append(body)
            ws_service._handle_response({"jsonrpc": "2.0", "id": body["id"], "result": {}})

        websocket = MagicMock()
        websocket.closed = False
        websocket.send_str = send_str
        ws_service.websocket = websocket

        await ws_service.call("Server.GetRPCVersion")
        await ws_service.call("Client.SetVolume", {"id": MAC})

        assert sent == [
            {"jsonrpc": "2.0", "method": "Server.GetRPCVersion", "id": 1},
            {"jsonrpc": "2.0", "method": "Client.SetVolume", "id": 2, "params": {"id": MAC}},
        ]

    async def test_nothing_is_sent_without_a_socket(self, ws_service):
        """With the socket gone a request fails at once, naming it: there is no
        other way to snapserver to fall back to."""
        ws_service.websocket = None

        with pytest.raises(SnapcastRequestError, match="Server.GetRPCVersion: control WebSocket not connected"):
            await ws_service.call("Server.GetRPCVersion")

        assert ws_service.request_id == 0
