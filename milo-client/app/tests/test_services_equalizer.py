"""
Unit tests for EqualizerService.
"""
import asyncio
import copy
import logging
from pathlib import Path

import pytest
import yaml
from unittest.mock import AsyncMock, call, patch

from services.camilladsp_client import CamillaDspError
from tests.conftest import SHIPPED_CONFIG


@pytest.fixture
def shipped_daemon_config(mock_camilla_client):
    """The daemon running the config.yml this tree ships: a Mixer, then one
    Filter step per channel — the shape a one-step fixture cannot tell apart
    from a setter that fills only the first channel."""
    config = yaml.safe_load(SHIPPED_CONFIG.read_text())
    mock_camilla_client.get_config.return_value = config
    mock_camilla_client.read_config_file.return_value = config
    return config


class TestEqualizerServiceProperties:
    """Test EqualizerService property accessors."""

    def test_connected_property(self, equalizer_service):
        """Should return connection state."""
        assert equalizer_service.connected is True

    def test_compressor_property(self, equalizer_service):
        """Should return compressor state dict."""
        compressor = equalizer_service.compressor
        assert isinstance(compressor, dict)
        assert "enabled" in compressor
        assert "threshold" in compressor
        assert "ratio" in compressor

    def test_loudness_property(self, equalizer_service):
        """Should return loudness state dict."""
        loudness = equalizer_service.loudness
        assert isinstance(loudness, dict)
        assert "enabled" in loudness
        assert "high_boost" in loudness
        assert "low_boost" in loudness


class TestEqualizerServiceFilters:
    """Test EqualizerService filter operations."""

    @pytest.mark.asyncio
    async def test_get_filters_returns_list(self, equalizer_service):
        """Should return list of EQ filters."""
        filters = await equalizer_service.get_filters()
        assert isinstance(filters, list)

    @pytest.mark.asyncio
    async def test_get_filters_parses_eq_bands(self, equalizer_service):
        """Should parse eq_band_ filters from config."""
        filters = await equalizer_service.get_filters()
        assert len(filters) == 2
        assert filters[0]["id"] == "eq_band_1"
        assert filters[1]["id"] == "eq_band_2"

    @pytest.mark.asyncio
    async def test_set_filter_updates_gain(self, equalizer_service, mock_camilla_client):
        """Should update filter gain in config."""
        result = await equalizer_service.set_filter("eq_band_1", gain=3.0)
        assert result is True
        mock_camilla_client.set_config.assert_called()


class TestEqualizerServiceVolume:
    """Test EqualizerService volume operations."""

    @pytest.mark.asyncio
    async def test_set_volume_clamps_value(self, equalizer_service):
        """Should clamp volume between -80 and 0 dB."""
        await equalizer_service.set_volume(-100)
        assert equalizer_service.volume_state["main"] == -80

        await equalizer_service.set_volume(10)
        assert equalizer_service.volume_state["main"] == 0

    @pytest.mark.asyncio
    async def test_set_mute_updates_state(self, equalizer_service, mock_camilla_client):
        """Should update mute state."""
        result = await equalizer_service.set_mute(True)
        assert result is True
        assert equalizer_service.volume_state["mute"] is True
        mock_camilla_client.set_mute.assert_called_with(True)


class TestEqualizerServiceCompressor:
    """Test EqualizerService compressor operations."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("eq_enabled", [True, False])
    async def test_an_enabled_compressor_is_piped_unless_the_eq_is_bypassed(
        self, equalizer_service, mock_camilla_client, shipped_daemon_config, eq_enabled
    ):
        """What breaks when this fails: a compressor shown on whose processor is
        defined but never piped compresses nothing, and one piped through a
        master bypass compresses with the EQ shown off — both heard only on a
        second physical unit. The times cross the wire in ms, CamillaDSP reads s."""
        if not eq_enabled:
            assert await equalizer_service.set_equalizer_enabled(False) is True

        assert await equalizer_service.set_compressor(
            enabled=True, threshold=-18.0, ratio=3.0, attack=12.0, release=250.0, makeup_gain=2.0
        ) is True

        pushed = mock_camilla_client.set_config.call_args.args[0]
        assert pushed["processors"]["compressor"]["parameters"] == {
            "channels": 2, "threshold": -18.0, "factor": 3.0,
            "attack": 0.012, "release": 0.25, "makeup_gain": 2.0,
        }
        piped = {"type": "Processor", "name": "compressor"} in pushed["pipeline"]
        assert piped is eq_enabled

    @pytest.mark.asyncio
    async def test_a_disabled_compressor_leaves_both_the_pipeline_and_the_processors(
        self, equalizer_service, mock_camilla_client, shipped_daemon_config
    ):
        """A pipeline step naming a processor no longer defined is a config the
        daemon refuses; one still defined and piped keeps compressing with the
        compressor shown off."""
        assert await equalizer_service.set_compressor(enabled=True) is True

        assert await equalizer_service.set_compressor(enabled=False) is True

        pushed = mock_camilla_client.set_config.call_args.args[0]
        assert "compressor" not in pushed["processors"]
        assert {"type": "Processor", "name": "compressor"} not in pushed["pipeline"]


class TestEqualizerServiceLoudness:
    """Test EqualizerService loudness operations."""

    @pytest.mark.asyncio
    async def test_set_loudness_enabled(self, equalizer_service, mock_camilla_client):
        """Should enable CamillaDSP's native Loudness filter on the main fader."""
        config = mock_camilla_client.get_config.return_value
        result = await equalizer_service.set_loudness(enabled=True, low_boost=10.0, high_boost=6.0,
                                                      reference_level=-20.0)
        assert result is True
        assert equalizer_service.loudness["enabled"] is True
        assert equalizer_service.loudness["low_boost"] == 10.0
        assert equalizer_service.loudness["high_boost"] == 6.0
        assert config["filters"]["loudness"]["type"] == "Loudness"
        assert config["filters"]["loudness"]["parameters"]["fader"] == "Main"
        assert "loudness" in config["pipeline"][0]["names"]


class TestEqualizerServiceCrossover:
    """Test EqualizerService crossover operations."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setter, name, kind", [
        ("set_crossover", "crossover_highpass", "Highpass"),
        ("set_lowpass", "crossover_lowpass", "Lowpass"),
    ])
    @pytest.mark.parametrize("eq_enabled", [True, False])
    async def test_a_crossover_filter_is_piped_on_every_channel(
        self, equalizer_service, mock_camilla_client, shipped_daemon_config,
        setter, name, kind, eq_enabled
    ):
        """What breaks when this fails: a sub/sat zone whose satellite plays full
        range (no highpass) or a sub that plays everything (no lowpass) — the
        filter defined but unpiped, piped on one channel of the shipped config's
        per-channel Filter steps, or held back by the EQ bypass, which gates the
        effects and never the crossover. Only a second physical unit shows it."""
        if not eq_enabled:
            assert await equalizer_service.set_equalizer_enabled(False) is True

        assert await getattr(equalizer_service, setter)(enabled=True, frequency=120.0, q=0.5) is True

        pushed = mock_camilla_client.set_config.call_args.args[0]
        assert pushed["filters"][name]["parameters"] == {"type": kind, "freq": 120.0, "q": 0.5}
        filter_steps = [step for step in pushed["pipeline"] if step["type"] == "Filter"]
        for channel in range(pushed["devices"]["playback"]["channels"]):
            step = next(step for step in filter_steps if channel in step["channels"])
            assert name in step["names"], f"channel {channel} plays without {name}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setter", ["set_crossover", "set_lowpass"])
    async def test_disabling_an_absent_crossover_does_not_reload_the_pipeline(
        self, measured_daemon, setter
    ):
        """The server disables both filters on every admission of a client with
        no zone, and applying a config restarts CamillaDSP's processing — so a
        push that changes nothing must reach the daemon not at all."""
        service, client = measured_daemon
        assert await getattr(service, setter)(enabled=False, frequency=80.0, q=0.707) is True

        client.set_config.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setter", ["set_crossover", "set_lowpass"])
    async def test_re_enabling_an_identical_crossover_does_not_reload_the_pipeline(
        self, measured_daemon, setter
    ):
        """A zone's crossover is re-applied on every admission of its members,
        and the daemon hands the filter back with a `description: null` the
        setter never writes: compared as written, every one reloaded."""
        service, client = measured_daemon
        await getattr(service, setter)(enabled=True, frequency=90.0, q=0.707)
        assert client.set_config.call_count == 1

        assert await getattr(service, setter)(enabled=True, frequency=90.0, q=0.707) is True

        assert client.set_config.call_count == 1

    @pytest.mark.asyncio
    async def test_a_daemon_running_no_config_is_always_sent_one(self, measured_daemon):
        """A daemon with no config loaded (started with `-w`, its config refused)
        answers GetConfigJson with null, and the setter edits config.yml instead.
        That file is not what the daemon runs, so a push that matches it is still
        sent: compared against it, the push reads as no change, the route answers
        200 and the room stays silent."""
        service, client = measured_daemon
        shipped = client.get_config.side_effect()
        client.get_config.side_effect = None
        client.get_config.return_value = None
        client.get_config_file_path.return_value = "/etc/camilladsp/config.yml"
        client.read_config_file.side_effect = lambda path: copy.deepcopy(shipped)

        assert await service.set_crossover(enabled=False, frequency=80.0, q=0.707) is True

        client.set_config.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setter", ["set_crossover", "set_lowpass"])
    async def test_disabling_a_present_crossover_still_reloads_the_pipeline(
        self, measured_daemon, setter
    ):
        """The early return must not swallow the change it exists to deliver."""
        service, client = measured_daemon
        await getattr(service, setter)(enabled=True, frequency=90.0, q=0.707)

        assert await getattr(service, setter)(enabled=False, frequency=90.0, q=0.707) is True

        assert client.set_config.call_count == 2
        pushed = client.set_config.call_args.args[0]
        assert not any(name.startswith("crossover_") for name in pushed["filters"])
        assert not any(
            name.startswith("crossover_")
            for step in pushed["pipeline"] if step["type"] == "Filter" for name in step["names"]
        )


class TestEqualizerServiceLevels:
    """Test EqualizerService audio level operations."""

    @pytest.mark.asyncio
    async def test_the_signal_peak_is_the_playback_peak_before_the_fader(
        self, equalizer_service, mock_camilla_client
    ):
        """A levels poll reads the playback peak and the fader, nothing else.

        What breaks when this fails: the server's meter draws `signal_peak`, so
        a room at -45 dB would fill a tenth of the bar whatever plays; and the
        server polls this at 10 Hz while the EQ modal targets the satellite, so
        an extra read queues behind the client's single socket lock.
        """
        mock_camilla_client.reset_mock()
        mock_camilla_client.get_playback_peak_since.return_value = [-52.0, -53.5]
        mock_camilla_client.get_volume.return_value = -45.0

        levels = await equalizer_service.get_levels()

        assert sorted(c[0] for c in mock_camilla_client.mock_calls) == [
            "get_playback_peak_since", "get_volume",
        ]
        assert levels == {
            "available": True,
            "output_peak": [-52.0, -53.5],
            "signal_peak": [-7.0, -8.5],
        }


class TestRoomIsSilent:
    """Whether a push may reboot this speaker (app_update.py): only when what
    reached it over the last few seconds is silence, and never on a guess."""

    @pytest.mark.parametrize("peaks, silent", [
        ([-1000.0, -1000.0], True),   # digital silence, as CamillaDSP reads it
        ([-1000.0, -31.5], False),    # one channel carries music
        ([-79.0, -1000.0], False),    # quiet, but not silence
    ])
    @pytest.mark.asyncio
    async def test_the_capture_peak_over_the_window_decides(
        self, equalizer_service, mock_camilla_client, peaks, silent
    ):
        from services.equalizer import SILENCE_WINDOW_S

        mock_camilla_client.get_capture_peak_since.return_value = peaks

        assert await equalizer_service.room_is_silent() is silent
        mock_camilla_client.get_capture_peak_since.assert_awaited_once_with(SILENCE_WINDOW_S)

    @pytest.mark.parametrize("answer", [[], None, ["n/a"]], ids=["no-chunk", "null", "garbage"])
    @pytest.mark.asyncio
    async def test_an_answer_that_says_nothing_is_not_silence(
        self, equalizer_service, mock_camilla_client, answer
    ):
        """No chunk captured in the window is a stalled capture, which says
        nothing about the room."""
        mock_camilla_client.get_capture_peak_since.return_value = answer

        assert await equalizer_service.room_is_silent() is None

    @pytest.mark.asyncio
    async def test_a_daemon_that_cannot_answer_is_not_silence(self, equalizer_service, mock_camilla_client):
        mock_camilla_client.get_capture_peak_since.side_effect = CamillaDspError("refused")

        assert await equalizer_service.room_is_silent() is None

    @pytest.mark.asyncio
    async def test_no_connection_is_not_silence(self, equalizer_service, mock_camilla_client):
        equalizer_service._connected = False

        assert await equalizer_service.room_is_silent() is None
        mock_camilla_client.get_capture_peak_since.assert_not_awaited()

    def test_the_window_fits_in_the_history_camilladsp_keeps(self):
        """CamillaDSP keeps 1024 chunks of level history
        (`ValueHistory::new(1024, 2)`) and answers a longer window from what it
        has: past it, a silence shorter than the window would read as one."""
        from services.equalizer import SILENCE_WINDOW_S

        devices = yaml.safe_load(SHIPPED_CONFIG.read_text())["devices"]
        history_s = 1024 * devices["chunksize"] / devices["samplerate"]
        assert 0 < SILENCE_WINDOW_S < history_s, (
            f"SILENCE_WINDOW_S ({SILENCE_WINDOW_S} s) must fit in the {history_s:.1f} s "
            "of history CamillaDSP keeps at the shipped chunk size"
        )


def _answer_one_at_a_time(client, answers, hold):
    """Make the mocked daemon answer as CamillaDSP does: one command at a time, in order.

    `CamillaDspClient._query` holds a FIFO lock around each round trip on the
    daemon's single socket, so a command sent while another is in flight waits
    behind it. The first `hold` call stays in flight until `release` is set:
    the round trip a reconnect leaves open. `wire` is what the daemon received,
    in the order it answered.
    """
    socket = asyncio.Lock()
    in_flight, release = asyncio.Event(), asyncio.Event()
    wire = []

    def answering(name, answer):
        async def round_trip(*args):
            async with socket:
                if name == hold and not in_flight.is_set():
                    in_flight.set()
                    await release.wait()
                wire.append((name, *copy.deepcopy(args)))
                return copy.deepcopy(answer)
        return round_trip

    for name, answer in answers.items():
        getattr(client, name).side_effect = answering(name, answer)
    return wire, in_flight, release


async def _start_until_parked(coro):
    """Start `coro` as a task and come back once it is suspended on its first lock.

    A coroutine runs synchronously up to its first real suspension, so by the
    time the event it sets on entry wakes this one, it is parked on whichever
    lock it met first — the config lock or the daemon's socket.
    """
    entered = asyncio.Event()

    async def run():
        entered.set()
        return await coro

    task = asyncio.create_task(run())
    await entered.wait()
    return task


class TestStuckRateAdjust:
    """The probe restarts a daemon whose rate adjust has locked into underruns.

    A satellite runs the same CamillaDSP 4.x as the server, which can lock its
    rate adjust and underrun every ~18 s for as long as it runs
    (services/rate_adjust_watch.py). If this fails, the speaker lags the others
    until someone restarts it by hand. The argv is asserted because it is the
    contract: the policy grants `stop` and `start` on this one unit, nothing
    else.
    """

    @pytest.fixture
    def watched(self, equalizer_service, mock_camilla_client, monkeypatch):
        now = [0.0]
        equalizer_service._clock = lambda: now[0]
        process = AsyncMock()
        process.communicate.return_value = (b"", b"")
        process.returncode = 0
        exec_ = AsyncMock(return_value=process)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_)
        return equalizer_service, mock_camilla_client, exec_, now

    @staticmethod
    async def probe_for(service, now, seconds):
        from services.equalizer import RECONNECT_DELAY
        start = now[0]
        while now[0] <= start + seconds:
            await service._probe_connection()
            now[0] += RECONNECT_DELAY

    @pytest.mark.asyncio
    async def test_a_rate_adjust_stuck_past_the_hold_stops_then_starts_the_daemon(self, watched):
        from services.rate_adjust_watch import HOLD_S
        service, client, exec_, now = watched
        client.get_rate_adjust.return_value = 0.995

        await self.probe_for(service, now, HOLD_S + 30)

        assert [c.args for c in exec_.await_args_list] == [
            ("sudo", "-n", "systemctl", "stop", "milo-client-camilladsp.service"),
            ("sudo", "-n", "systemctl", "start", "milo-client-camilladsp.service"),
        ]

    @pytest.mark.asyncio
    async def test_a_failed_start_is_tried_again_rather_than_leaving_the_room_silent(self, watched):
        """A start refused once must not leave the daemon stopped: no reading
        would come from it to try again."""
        from services.rate_adjust_watch import HOLD_S
        service, client, exec_, now = watched
        client.get_rate_adjust.return_value = 0.995
        refused = AsyncMock()
        refused.communicate.return_value = (b"", b"Job failed")
        refused.returncode = 1
        accepted = exec_.return_value
        exec_.side_effect = [accepted, refused, accepted]

        await self.probe_for(service, now, HOLD_S + 30)

        assert [c.args[3] for c in exec_.await_args_list] == ["stop", "start", "start"]

    @pytest.mark.asyncio
    async def test_nothing_is_restarted_while_the_camilladsp_update_runs(self, watched):
        """The update stops and starts the same unit; a start from here would
        bring the daemon up under the installer."""
        from services.rate_adjust_watch import HOLD_S
        service, client, exec_, now = watched
        client.get_rate_adjust.return_value = 0.995
        service.camilladsp_update = type("Update", (), {"update_in_progress": True})()

        await self.probe_for(service, now, 2 * HOLD_S)

        exec_.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_rate_adjust_read_keeps_the_connection(self, watched):
        """A daemon that answers GetState is alive: refusing GetRateAdjust must
        not make every probe reconnect and restore."""
        service, client, exec_, now = watched
        client.get_rate_adjust.side_effect = CamillaDspError("refused")

        await service._probe_connection()

        assert service.connected is True
        assert service._client is client

    @pytest.mark.asyncio
    async def test_a_healthy_rate_adjust_restarts_nothing(self, watched):
        from services.rate_adjust_watch import HOLD_S
        service, client, exec_, now = watched
        client.get_rate_adjust.return_value = 1.0002

        await self.probe_for(service, now, 10 * HOLD_S)

        exec_.assert_not_awaited()
        assert service.connected is True


class TestEqualizerServiceConnection:
    """Test EqualizerService connection handling."""

    @pytest.mark.asyncio
    async def test_connect_when_the_daemon_is_not_there(self):
        """Should answer False, and leave no half-built client behind.

        This is the cold boot: milo-client-camilladsp.service is ordered After=
        this unit, so the daemon is not listening yet and the first attempt
        always lands here. The loop owns the retry — what it must not inherit is
        a `_client` that looks connected.
        """
        refuses = AsyncMock()
        refuses.connect.side_effect = OSError("connection refused")
        with patch("services.equalizer.CamillaDspClient", return_value=refuses):
            from services.equalizer import EqualizerService
            service = EqualizerService()
            result = await service._connect_once()
            assert result is False
            assert service.connected is False
            assert service._client is None

    @pytest.mark.asyncio
    async def test_connect_once_skips_when_already_connected(self, equalizer_service):
        """Should return True immediately when already connected."""
        result = await equalizer_service._connect_once()
        assert result is True
        assert equalizer_service.connected is True

    @pytest.mark.asyncio
    async def test_probe_detects_dead_connection(self, equalizer_service, mock_camilla_client):
        """Should mark disconnected when probe fails."""
        mock_camilla_client.get_state.side_effect = IOError("Connection refused")
        await equalizer_service._probe_connection()
        assert equalizer_service.connected is False
        assert equalizer_service._client is None

    @pytest.mark.asyncio
    async def test_probe_keeps_connected_on_success(self, equalizer_service, mock_camilla_client):
        """Should stay connected when probe succeeds."""
        mock_camilla_client.get_state.return_value = "Running"
        await equalizer_service._probe_connection()
        assert equalizer_service.connected is True

    @pytest.mark.asyncio
    async def test_restore_after_reconnect_sets_volume(self, equalizer_service, mock_camilla_client):
        """Should restore cached volume and mute after reconnection."""
        equalizer_service._volume = {"main": -25.0, "mute": False}
        await equalizer_service._restore_after_reconnect()
        mock_camilla_client.set_volume.assert_called_with(-25.0)
        mock_camilla_client.set_mute.assert_called_with(False)

    @pytest.mark.asyncio
    async def test_a_mute_sent_during_the_reconnect_restore_is_not_undone(
        self, equalizer_service, mock_camilla_client
    ):
        """The last mute the daemon receives must be the last one the server sent.

        The restore pushes the cached volume, then the cached mute, one round
        trip each. A mute read before the first one is replayed after a mute
        that landed during it: the server got 200 `muted: true` and the room
        plays.
        """
        await equalizer_service.set_volume(-30.0)
        await equalizer_service.set_mute(False)
        wire, in_flight, release = _answer_one_at_a_time(
            mock_camilla_client, {"set_volume": None, "set_mute": None}, hold="set_volume"
        )

        restore = asyncio.create_task(equalizer_service._restore_after_reconnect())
        await in_flight.wait()
        mute = await _start_until_parked(equalizer_service.set_mute(True))
        release.set()

        assert await restore is True
        assert await mute is True
        mutes = [args[0] for name, *args in wire if name == "set_mute"]
        assert mutes[-1] is True, wire

    @pytest.mark.asyncio
    @pytest.mark.parametrize("change, landed", [
        pytest.param(
            lambda service: service.set_gain(-2.0),
            lambda config: config["filters"]["gain_trim"]["parameters"]["gain"] == -2.0,
            id="trim",
        ),
        pytest.param(
            lambda service: service.set_compressor(enabled=True, threshold=-18.0),
            lambda config: "compressor" in config["processors"],
            id="compressor",
        ),
        pytest.param(
            lambda service: service.set_loudness(enabled=True, reference_level=-20.0),
            lambda config: "loudness" in config["filters"],
            id="loudness",
        ),
    ])
    async def test_a_setter_racing_the_post_connect_load_keeps_its_change(
        self, equalizer_service, mock_camilla_client, change, landed
    ):
        """A setter acknowledged during the post-connect reload must reach the daemon.

        The reload rewrites the compressor, loudness and trim caches from the
        config it fetched. A setter that wrote its cache while that fetch was in
        flight then built its config from the overwritten cache: the effect was
        dropped — for the trim, nothing was sent at all — and the route answered
        200.
        """
        wire, in_flight, release = _answer_one_at_a_time(
            mock_camilla_client,
            {"get_config": mock_camilla_client.get_config.return_value, "set_config": None},
            hold="get_config",
        )

        load = asyncio.create_task(equalizer_service._load_state_from_config())
        await in_flight.wait()
        setter = await _start_until_parked(change(equalizer_service))
        release.set()
        await load

        assert await setter is True
        sent = [args[0] for name, *args in wire if name == "set_config"]
        assert sent and landed(sent[-1]), wire

    @pytest.mark.asyncio
    async def test_exec_never_opens_a_connection_of_its_own(self, mock_camilla_client):
        """A command must not reach a daemon the loop has not restored yet.

        CamillaDSP comes up muted at its unit's `--gain` floor, and only the
        connection loop pushes the cached volume and mute over it. A command
        that connected here would run against the bare fader — which is exactly
        what the server's `PUT /equalizer/mute` did on 2026-09-20.
        """
        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client) as factory:
            from services.equalizer import EqualizerService
            service = EqualizerService()
            assert service.connected is False

            with pytest.raises(ConnectionError):
                await service._exec(lambda c: c.set_mute(False))

            factory.assert_not_called()
            mock_camilla_client.set_mute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exec_marks_disconnected_so_the_loop_takes_over(self, mock_camilla_client):
        """A failed call hands the connection back to the loop, which restores it.

        Without this the service would keep a client the daemon has dropped and
        every later command would fail down the same dead socket.
        """
        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            from services.equalizer import EqualizerService
            service = EqualizerService()
            service._client = mock_camilla_client
            service._connected = True

            async def fails(client):
                raise IOError("Connection lost")

            with pytest.raises(IOError):
                await service._exec(fails)

            assert service.connected is False

    @pytest.mark.asyncio
    async def test_a_push_that_lands_before_the_loop_is_deferred_not_applied_bare(
        self, mock_camilla_client
    ):
        """The 2026-09-20 sequence, replayed against a daemon the loop has not reached.

        The server pushes the level, then unmutes unconditionally
        (`websocket.py::_apply_target_volume_to_client`). Both must be refused
        while there is no restored connection, and both must survive in the
        cache so the loop replays them — volume first, unmute second. The
        ordering is the point: reversed, the fader opens before it is set.
        """
        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            from services.equalizer import EqualizerService
            service = EqualizerService()

            assert await service.set_volume(-52.8) is False
            assert await service.set_mute(False) is False
            mock_camilla_client.set_mute.assert_not_awaited()

            # The loop gets there; it is the only path that connects.
            service._client = mock_camilla_client
            service._connected = True
            await service._restore_after_reconnect()

        assert mock_camilla_client.method_calls == [
            call.set_volume(-52.8),
            call.set_mute(False),
        ]

    @pytest.mark.asyncio
    async def test_the_level_is_restored_before_the_config_is_read(
        self, mock_camilla_client
    ):
        """Order inside the loop, not just between the loop and everything else.

        `_load_state_from_config` goes through `_exec`, which no longer
        reconnects, so a failure there clears `_connected` and skips whatever
        comes after it. With the config read first, that left the cached level
        unsent and the speaker muted at its `--gain` floor until the next pass.
        Reading the config after means a failed read costs the EQ state it was
        fetching, never the level.
        """
        from services.equalizer import EqualizerService
        service = EqualizerService()
        service._client = mock_camilla_client
        service._connected = True

        order = []
        async def restore():
            order.append("restore")
            return True
        async def load():
            order.append("load")
        service._restore_after_reconnect = restore
        service._load_state_from_config = load
        service._connect_once = AsyncMock(return_value=True)
        service._probe_connection = AsyncMock()

        async def stop_after_first_pass(_delay):
            service._running = False
        with patch("services.equalizer.asyncio.sleep", stop_after_first_pass):
            await service._connection_loop()

        assert order == ["restore", "load"]

    @pytest.mark.asyncio
    async def test_a_restore_that_fails_still_costs_a_backoff(self):
        """A connect that succeeds and a restore that then fails must not spin.

        The delay used to be slept only when `_connect_once` itself failed, so
        this path — connect ok, the restore refused, `_exec` clears `_connected`
        — went straight back to connecting with no wait: two log lines a pass,
        for as long as the daemon refused. A restore that lands followed by a
        config read that fails is the other connect-then-fail pass, pinned by
        test_a_config_read_refused_after_the_restore_backs_off.
        """
        from services.equalizer import EqualizerService, RECONNECT_DELAY
        service = EqualizerService()
        service._probe_connection = AsyncMock()
        service._load_state_from_config = AsyncMock()

        # The loop is stopped by counting passes, not by the sleep it is meant
        # to take — otherwise the very defect under test (never sleeping) would
        # hang the suite instead of failing it.
        passes = []
        async def connect_once():
            passes.append(1)
            if len(passes) >= 3:
                service._running = False
            service._connected = True
            return True
        service._connect_once = connect_once

        async def restore_then_drop():
            service._connected = False
            raise ConnectionError("Not connected to CamillaDSP")
        service._restore_after_reconnect = restore_then_drop

        slept = []
        with patch("services.equalizer.asyncio.sleep", AsyncMock(side_effect=lambda d: slept.append(d))):
            await service._connection_loop()

        assert slept, "the loop retried without waiting: a refusing daemon would spin"
        assert slept[0] == RECONNECT_DELAY, (
            f"a daemon that accepted the connect and refused the restore was retried "
            f"after {slept[0]}s: only a connect nothing listened to earns the short retry"
        )
        assert slept == sorted(slept) and slept[-1] > slept[0], (
            f"the backoff never grew: {slept}. A delay reset on every successful "
            f"connect churns a fresh client every RECONNECT_DELAY for ever."
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refused, error", [
        pytest.param(
            "get_config", TimeoutError("CamillaDSP did not answer GetConfigJson within 5s"),
            id="starved",
        ),
        pytest.param(
            "read_config_file", CamillaDspError("CamillaDSP refused ReadConfigFile"),
            id="unreadable",
        ),
    ])
    async def test_a_config_read_refused_after_the_restore_backs_off(self, refused, error):
        """A restore that lands and a config read that then fails must back off too.

        `_load_state_from_config` swallows its own exception, so the refused
        read shows only as `_exec` clearing `_connected`, and the idle probe
        loop exits at once. Marked usable as soon as the restore landed, that
        pass skipped the backoff and reset the delay: a GetConfigJson timing out
        under CPU starvation reconnected, restored and logged at the pace of the
        timeout for ever, and a config file the daemon cannot read became a hot
        loop — 20 868 connects in one second against a fake daemon.

        The daemon is the only stand-in: the connect, the restore, the config
        read and `_exec` are the service's own.
        """
        from services.equalizer import EqualizerService

        daemon = AsyncMock()
        daemon.get_config.return_value = None  # no graph loaded: the file is read instead
        daemon.get_config_file_path.return_value = "/var/lib/milo-client/camilladsp/config.yml"
        getattr(daemon, refused).side_effect = error

        with patch("services.equalizer.CamillaDspClient", return_value=daemon):
            service = EqualizerService()

            # Stopped by counting connects, never by the sleep under test.
            connects = []
            async def connect():
                connects.append(1)
                if len(connects) >= 3:
                    service._running = False
            daemon.connect.side_effect = connect

            slept = []
            with patch("services.equalizer.asyncio.sleep", AsyncMock(side_effect=lambda d: slept.append(d))):
                await service._connection_loop()

        assert getattr(daemon, refused).await_count == len(connects), (
            f"{refused} was not reached on every pass: the path under test never ran"
        )
        assert daemon.set_mute.await_count == len(connects), (
            "the restore did not land on every pass: this is the refused-restore case, not this one"
        )
        assert slept, "a config read refused after the restore retried without waiting: a hot loop"
        assert slept == sorted(slept) and slept[-1] > slept[0], (
            f"the backoff never grew: {slept}. A delay reset by a restore whose "
            f"config read then failed reconnects at the pace of the failure for ever."
        )

    @pytest.mark.asyncio
    async def test_a_session_that_worked_is_retried_without_waiting(self):
        """A socket lost after a usable session must not cost a backoff.

        `_exec` no longer reconnects, so every `/equalizer/*` call answers 400
        until the loop is back. Sleeping there spends the server's sync retries
        (6 at 3 s) on a daemon that is most likely already up — measured cost of
        a lone DSP restart, before this: ~10 s of refusals instead of ~5.
        """
        from services.equalizer import EqualizerService
        service = EqualizerService()
        service._load_state_from_config = AsyncMock()
        service._restore_after_reconnect = AsyncMock(return_value=True)

        passes = []
        async def connect_once():
            passes.append(1)
            service._connected = True
            return True
        service._connect_once = connect_once

        async def drop_on_first_probe():
            service._connected = False
            if len(passes) >= 2:
                service._running = False
        service._probe_connection = drop_on_first_probe

        slept = []
        async def record(delay):
            slept.append(delay)
        with patch("services.equalizer.asyncio.sleep", record):
            await service._connection_loop()

        # The idle probe sleeps; the reconnect must not add its own on top.
        assert len(slept) == len(passes), (
            f"{len(slept)} sleeps for {len(passes)} passes: a healthy session "
            f"that dropped paid a reconnect delay it did not owe"
        )

    @pytest.mark.asyncio
    async def test_a_refused_first_connect_is_retried_within_a_second(
        self, mock_camilla_client, caplog
    ):
        """The startup refusal must not cost the backoff a failing daemon earns.

        milo-client-camilladsp.service is ordered After= this unit, which is
        Type=notify, so the loop's first connect lands before the daemon has
        even started: refused by construction, and listening ~0.2 s later.
        Retried after the 5 s backoff, that refusal kept the room muted at its
        `--gain` floor for ~4.8 s after every boot, app push or crash, and spent
        two of the server's admission retries on 400s (Bureau, 2026-10-23). It
        happens on every start, so it is not worth a warning either.

        The daemon and the clock are the only stand-ins: the connect, the
        restore, the config read and the probe are the service's own.
        """
        from services.equalizer import EqualizerService

        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            service = EqualizerService()

            # A guard, not the stop: a regression must fail, not hang the suite.
            connects = []
            async def refused_then_listening():
                connects.append(1)
                if len(connects) >= 5:
                    service._running = False
                if len(connects) == 1:
                    raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 1234)")
            mock_camilla_client.connect.side_effect = refused_then_listening

            # Stopped at the first idle-probe wait, once the session is up.
            slept = []
            async def record(delay):
                slept.append(delay)
                if service.connected:
                    service._running = False

            caplog.set_level(logging.INFO)
            with patch("services.equalizer.asyncio.sleep", record):
                await service._connection_loop()

        assert slept[0] < 1.0, (
            f"the refused first connect was retried after {slept[0]}s: the room "
            f"sits muted at its floor for as long, on every start"
        )
        mock_camilla_client.set_volume.assert_awaited()  # the level was restored
        warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert warned == [], f"an ordinary start logged at warning: {warned}"

    @pytest.mark.asyncio
    async def test_a_daemon_that_never_listens_still_backs_off(
        self, mock_camilla_client, caplog
    ):
        """The short retry for a refusal must grow to the same ceiling, not spin.

        A refusal is retried quickly because at startup the daemon is a fraction
        of a second away. One that never comes up — a config it will not start
        on, a unit held stopped — must still back off like any other failure,
        and be reported at warning from the second refusal on.
        """
        from services.equalizer import EqualizerService, MAX_RECONNECT_DELAY

        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            service = EqualizerService()

            # Stopped by counting connects, never by the sleep under test.
            connects = []
            async def refuse():
                connects.append(1)
                if len(connects) >= 16:
                    service._running = False
                raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 1234)")
            mock_camilla_client.connect.side_effect = refuse

            slept = []
            caplog.set_level(logging.INFO)
            with patch("services.equalizer.asyncio.sleep", AsyncMock(side_effect=lambda d: slept.append(d))):
                await service._connection_loop()

        # Every pass waits, but the one that stopped the loop.
        assert len(slept) == len(connects) - 1, (
            f"{len(slept)} sleeps for {len(connects)} refused connects: a daemon "
            f"that never listens is reconnected in a hot loop"
        )
        assert MAX_RECONNECT_DELAY in slept, f"the backoff never reached its ceiling: {slept}"
        ceiling = slept.index(MAX_RECONNECT_DELAY)
        growth = slept[:ceiling + 1]
        assert all(a < b for a, b in zip(growth, growth[1:])), f"the backoff did not grow: {slept}"
        assert all(d == MAX_RECONNECT_DELAY for d in slept[ceiling:]), f"the backoff left its ceiling: {slept}"
        warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warned) == len(connects) - 1, (
            f"{len(warned)} warnings for {len(connects)} refusals: only the first one is expected"
        )

    @pytest.mark.asyncio
    async def test_a_refusal_after_a_session_is_reported_at_warning(
        self, mock_camilla_client, caplog
    ):
        """Only the process's first attempt is refused quietly.

        That one is every start's. A refusal once a session was up is a daemon
        that went away — a crash, an OOM kill — and logged as "not listening
        yet" at info it would be invisible to every read that greps WARNING.
        """
        from services.equalizer import EqualizerService

        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            service = EqualizerService()

            # Stopped by counting connects, never by the sleep under test.
            connects = []
            async def up_then_gone():
                connects.append(1)
                if len(connects) >= 2:
                    service._running = False
                    raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 1234)")
            mock_camilla_client.connect.side_effect = up_then_gone
            # The idle probe finds the daemon gone.
            mock_camilla_client.get_state.side_effect = ConnectionError(
                "Lost connection to CamillaDSP during GetState"
            )

            caplog.set_level(logging.INFO)
            with patch("services.equalizer.asyncio.sleep", AsyncMock()):
                await service._connection_loop()

        assert len(connects) == 2, "the session never dropped: the path under test never ran"
        refusal = [r.levelno for r in caplog.records if "Connect call failed" in r.getMessage()]
        assert refusal == [logging.WARNING], (
            "a daemon that refused after a session was up was not reported at warning"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        pytest.param(TimeoutError("timed out during opening handshake"), id="timeout"),
        pytest.param(CamillaDspError("CamillaDSP answered GetVersion with 'Ok'"), id="handshake"),
    ])
    async def test_a_connect_that_fails_otherwise_keeps_the_backoff(self, mock_camilla_client, error):
        """Only a refusal earns the short retry.

        A connect that times out or fails its version handshake reached
        something that does not answer as CamillaDSP — a starved daemon, a
        foreign listener — and retrying it every half second is the churn the
        backoff exists to prevent. TimeoutError is an OSError, so a refusal
        caught as one would take it too.
        """
        from services.equalizer import EqualizerService, RECONNECT_DELAY

        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            service = EqualizerService()

            # Stopped by counting connects, never by the sleep under test.
            connects = []
            async def fail():
                connects.append(1)
                if len(connects) >= 2:
                    service._running = False
                raise error
            mock_camilla_client.connect.side_effect = fail

            slept = []
            with patch("services.equalizer.asyncio.sleep", AsyncMock(side_effect=lambda d: slept.append(d))):
                await service._connection_loop()

        assert slept == [RECONNECT_DELAY], (
            f"a connect that failed with {type(error).__name__} was retried after {slept}"
        )

    @pytest.mark.asyncio
    async def test_a_first_connect_restores_the_startup_floor_not_unity(
        self, mock_camilla_client
    ):
        """Before the server's first push, the loop must push the floor, not 0 dB.

        `_restore_after_reconnect` runs on the first connect too, so the cache's
        initial value is what the fader holds while the server is still
        resolving the client's level. At unity that is a speaker at full scale.
        """
        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            from services.equalizer import EqualizerService, STARTUP_GAIN_DB
            service = EqualizerService()
            service._client = mock_camilla_client
            service._connected = True

            await service._restore_after_reconnect()

        mock_camilla_client.set_volume.assert_awaited_once_with(STARTUP_GAIN_DB)
        mock_camilla_client.set_mute.assert_awaited_once_with(True)

    @pytest.mark.asyncio
    async def test_a_reconnect_closes_the_client_it_replaces(self, equalizer_service):
        """Letting go of a client is not the same as closing its socket.

        A command the daemon *refused* clears `_connected` exactly like a dead
        socket does, but leaves the connection open and in step. The client's
        own read and ping tasks hold it alive, so overwriting `_client` does not
        collect it — it would go on pinging the local daemon every 20 s, one
        orphan per refused push from the server.
        """
        stale = equalizer_service._client
        equalizer_service._connected = False

        with patch("services.equalizer.CamillaDspClient", return_value=AsyncMock()):
            assert await equalizer_service._connect_once() is True

        stale.disconnect.assert_awaited_once()
        assert equalizer_service._client is not stale

    @pytest.mark.asyncio
    async def test_a_probe_that_finds_the_daemon_gone_closes_it_too(
        self, equalizer_service, mock_camilla_client
    ):
        """Same reason on the other path that drops a client."""
        mock_camilla_client.get_state.side_effect = IOError("Connection refused")

        await equalizer_service._probe_connection()

        assert equalizer_service._client is None
        mock_camilla_client.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_connection_loop_cleans_up(self, equalizer_service):
        """Should cancel the background task on stop."""
        equalizer_service.start_connection_loop()
        assert equalizer_service._reconnect_task is not None
        await equalizer_service.stop_connection_loop()
        assert equalizer_service._running is False


class TestEqualizerServiceStatusPayload:
    """get_status must expose mono and master enabled so the backend/frontend
    can render per-target state (the local /status already returns both)."""

    @pytest.mark.asyncio
    async def test_status_includes_mono_and_enabled(self, equalizer_service):
        """Should report mono and equalizer_enabled in the status payload."""
        equalizer_service._mono = True
        equalizer_service._equalizer_enabled = False
        status = await equalizer_service.get_status()
        assert status["mono"] is True
        assert status["equalizer_enabled"] is False


class TestEqualizerServiceHeadroomAndLoudness:
    """What the server computes, the satellite applies: the EQ headroom and the
    native loudness. The satellite keeps them in its config file, so they hold
    across its restarts before any server push."""

    @staticmethod
    def _heads(config):
        return [step["names"][0] for step in config["pipeline"] if step.get("type") == "Filter"]

    @pytest.mark.asyncio
    async def test_the_headroom_sent_with_a_band_lands_first_and_on_disk(
        self, equalizer_service, mock_camilla_client, tmp_path
    ):
        """First in the chain, so it attenuates before anything that boosts; in
        the file, so a satellite that restarts plays the same curve."""
        config = mock_camilla_client.get_config.return_value

        assert await equalizer_service.set_filter("eq_band_1", 6.0, headroom_db=-6.0) is True

        assert config["filters"]["headroom"]["parameters"]["gain"] == -6.0
        assert self._heads(config) == ["headroom"]
        assert "headroom" in (tmp_path / "config.yml").read_text()

    @pytest.mark.asyncio
    async def test_the_headroom_follows_the_master_toggle(self, equalizer_service, mock_camilla_client):
        """A bypassed EQ boosts nothing, so it is attenuated by nothing."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_filters_batch([{"id": "eq_band_1", "gain": 6.0}], headroom_db=-6.0)

        await equalizer_service.set_equalizer_enabled(False)
        assert "headroom" not in config["pipeline"][0]["names"]

        await equalizer_service.set_equalizer_enabled(True)
        assert self._heads(config) == ["headroom"]

    @pytest.mark.asyncio
    async def test_loudness_without_a_reference_is_refused_not_faked(
        self, equalizer_service, mock_camilla_client
    ):
        """The satellite declares no reference of its own; until the server sent
        one, enabling loudness is an error, never a success that plays nothing."""
        config = mock_camilla_client.get_config.return_value

        assert await equalizer_service.set_loudness(enabled=True) is False

        assert equalizer_service.loudness["enabled"] is False
        assert "loudness" not in config["filters"]

    @pytest.mark.asyncio
    async def test_a_satellite_restarted_bypassed_still_has_its_headroom(
        self, equalizer_service, mock_camilla_client
    ):
        """Bypassed, the headroom is out of the pipeline but kept in the file: a
        restart then finds it, and re-enabling the EQ (a bare enabled flag from
        the server) brings it back with the bands instead of leaving them to clip."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_filters_batch([{"id": "eq_band_1", "gain": 6.0}], headroom_db=-6.0)
        await equalizer_service.set_equalizer_enabled(False)
        assert config["filters"]["headroom"]["parameters"]["gain"] == -6.0

        equalizer_service._headroom_db = 0.0  # a fresh process
        await equalizer_service._load_state_from_config()
        await equalizer_service.set_equalizer_enabled(True)

        assert self._heads(config) == ["headroom"]

    @pytest.mark.asyncio
    async def test_a_restart_reads_both_back_from_the_config(self, equalizer_service, mock_camilla_client):
        config = mock_camilla_client.get_config.return_value
        config["filters"]["headroom"] = {"type": "Gain", "parameters": {"gain": -3.5}}
        config["filters"]["loudness"] = {"type": "Loudness", "parameters": {
            "fader": "Main", "reference_level": -20.0, "high_boost": 4.0, "low_boost": 9.0}}

        await equalizer_service._load_state_from_config()

        assert equalizer_service._headroom_db == -3.5
        assert equalizer_service.loudness == {
            "enabled": True, "high_boost": 4.0, "low_boost": 9.0, "reference_level": -20.0
        }

    @pytest.mark.asyncio
    async def test_load_state_survives_a_null_processors_section(
        self, equalizer_service, mock_camilla_client
    ):
        """The shipped config.yml has no `processors` section, and CamillaDSP
        4.1.3 hands it back as `processors: null` (measured on Bureau). The read
        stopped at that key and left every cache at its default, so after a
        restart with no re-admission a bare enable dropped the headroom and the
        boosted bands clipped, and a loudness change made while bypassed piped
        the loudness back in, audible with the EQ shown off."""
        config = mock_camilla_client.get_config.return_value
        config["processors"] = None
        config["filters"]["headroom"] = {"type": "Gain", "parameters": {"gain": -6.0}}
        config["filters"]["loudness"] = {"type": "Loudness", "parameters": {
            "fader": "Main", "reference_level": -20.0, "high_boost": 4.0, "low_boost": 9.0}}
        config["filters"]["gain_trim"] = {"type": "Gain", "parameters": {"gain": 2.0}}
        config["pipeline"][0]["names"] = []  # bands defined, none piped: bypassed
        config["pipeline"].append({"type": "Mixer", "name": "mono"})

        await equalizer_service._load_state_from_config()

        assert equalizer_service._headroom_db == -6.0
        assert equalizer_service.loudness == {
            "enabled": True, "high_boost": 4.0, "low_boost": 9.0, "reference_level": -20.0
        }
        assert equalizer_service.gain_db == 2.0
        assert equalizer_service.mono is True
        assert equalizer_service._equalizer_enabled is False
        assert equalizer_service.compressor["enabled"] is False

        await equalizer_service.set_equalizer_enabled(True)
        assert self._heads(config) == ["headroom"]


class TestShippedDeviceSections:
    """The `devices` and `mixers` this tree ships reach a unit already in service.

    The satellite's live config.yml is copied from the shipped one once, at
    first boot, and rewritten by every EQ change after that, so nothing else
    carries a correction to those two sections: a release that set
    `silence_timeout` to 0 left every paired satellite pausing on silence. They
    belong to the release; `filters` and `pipeline` are the room's EQ and
    belong to the unit.
    """

    @staticmethod
    def _shipped():
        return yaml.safe_load(SHIPPED_CONFIG.read_text())

    @pytest.mark.asyncio
    async def test_a_stale_devices_section_is_replaced_by_the_shipped_one(
        self, equalizer_service, mock_camilla_client
    ):
        live = mock_camilla_client.get_config.return_value
        live["devices"] = {**copy.deepcopy(live["devices"]), "silence_timeout": 10.0}
        live["mixers"] = {"stereo": copy.deepcopy(live["mixers"]["stereo"])}
        room_filters = copy.deepcopy(live["filters"])
        room_pipeline = copy.deepcopy(live["pipeline"])

        await equalizer_service._load_state_from_config()

        shipped = self._shipped()
        pushed = mock_camilla_client.set_config.await_args.args[0]
        assert pushed["devices"] == shipped["devices"]
        assert pushed["mixers"] == shipped["mixers"]
        assert pushed["filters"] == room_filters, "the room's EQ is the unit's, never the release's"
        assert pushed["pipeline"] == room_pipeline
        persisted = yaml.safe_load(Path(equalizer_service.config_file).read_text())
        assert persisted["devices"] == shipped["devices"], "the next boot would read the stale one"
        assert persisted["mixers"] == shipped["mixers"]

    @pytest.mark.asyncio
    async def test_the_level_is_sent_again_after_the_devices_reopen(
        self, equalizer_service, mock_camilla_client
    ):
        """New devices make CamillaDSP close and reopen both ends. The fader is
        sent again behind it, so the room's level never rests on the daemon
        keeping it across that (invariant 7: a bare fader is full scale)."""
        live = mock_camilla_client.get_config.return_value
        live["devices"] = {**copy.deepcopy(live["devices"]), "silence_timeout": 10.0}
        equalizer_service._volume = {"main": -52.8, "mute": False}

        await equalizer_service._load_state_from_config()

        names = [c[0] for c in mock_camilla_client.method_calls]
        assert "set_config" in names
        after = names[names.index("set_config"):]
        assert "set_volume" in after and "set_mute" in after, names
        mock_camilla_client.set_volume.assert_awaited_with(-52.8)
        mock_camilla_client.set_mute.assert_awaited_with(False)

    @pytest.mark.asyncio
    async def test_a_refused_shipped_section_is_not_retried_at_every_connect(
        self, equalizer_service, mock_camilla_client, caplog
    ):
        """A refusal drops the link (`_exec`), so trying again at the next
        connect would refuse again and keep every `/equalizer/*` call from the
        server answering 400 for as long as the release runs."""
        live = mock_camilla_client.get_config.return_value
        live["devices"] = {**copy.deepcopy(live["devices"]), "silence_timeout": 10.0}
        # A snapshot per call, as the daemon answers: it kept the stale sections.
        mock_camilla_client.get_config.side_effect = lambda: copy.deepcopy(live)
        mock_camilla_client.set_config.side_effect = CamillaDspError("SetConfigJson: Invalid config")

        with caplog.at_level(logging.ERROR):
            await equalizer_service._load_state_from_config()
        equalizer_service._connected = True  # the loop's reconnect
        await equalizer_service._load_state_from_config()

        assert mock_camilla_client.set_config.await_count == 1
        assert equalizer_service.connected
        assert any("refused the shipped devices" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_a_config_the_daemon_filled_in_is_not_stale(
        self, equalizer_service, mock_camilla_client
    ):
        """GetConfigJson hands back every optional key, unset ones as null
        (measured on CamillaDSP 3: `queuelimit`, `labels`, a source's `mute`).
        Read as a difference, that would reload the devices, and cut the sound,
        on every connect."""
        live = mock_camilla_client.get_config.return_value
        devices = copy.deepcopy(live["devices"])
        devices.update({"queuelimit": None, "resampler": None, "volume_limit": None})
        devices["capture"].update({"labels": None, "stop_on_inactive": None})
        mixers = copy.deepcopy(live["mixers"])
        for mixer in mixers.values():
            mixer.update({"description": None, "labels": None})
            for mapping in mixer["mapping"]:
                mapping["mute"] = None
                for source in mapping["sources"]:
                    source.update({"mute": None, "scale": None, "gain": float(source["gain"])})
        live["devices"], live["mixers"] = devices, mixers

        await equalizer_service._load_state_from_config()

        mock_camilla_client.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_shipped_config_is_reported_and_changes_nothing(
        self, mock_camilla_client, tmp_path, caplog
    ):
        live = mock_camilla_client.get_config.return_value
        live["devices"] = {**copy.deepcopy(live["devices"]), "silence_timeout": 10.0}
        with patch("services.equalizer.CamillaDspClient", return_value=mock_camilla_client):
            from services.equalizer import EqualizerService
            service = EqualizerService(
                config_file=str(tmp_path / "config.yml"),
                shipped_config_file=str(tmp_path / "missing.yml"),
            )
        service._client = mock_camilla_client
        service._connected = True
        live["filters"]["gain_trim"] = {"type": "Gain", "parameters": {"gain": 2.0}}

        with caplog.at_level(logging.ERROR):
            await service._load_state_from_config()

        mock_camilla_client.set_config.assert_not_awaited()
        assert any("missing.yml" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)
        assert service.gain_db == 2.0, "the room's own state is still read"


class TestEqualizerServiceMasterBypass:
    """Master EQ enable/disable = pipeline-only bypass mirroring the backend's
    bypass_effects/restore_effects: EQ bands + compressor + loudness leave the
    pipeline but their definitions stay, so restore re-pushes exact values."""

    @pytest.mark.asyncio
    async def test_disable_removes_eq_bands_from_pipeline_keeps_defs(self, equalizer_service, mock_camilla_client):
        """Disabling must strip eq_band_* from the pipeline (not just compressor/loudness)."""
        config = mock_camilla_client.get_config.return_value
        result = await equalizer_service.set_equalizer_enabled(False)
        assert result is True
        assert equalizer_service._equalizer_enabled is False
        names = config["pipeline"][0]["names"]
        assert "eq_band_1" not in names
        assert "eq_band_2" not in names
        # Definitions are preserved for restore
        assert "eq_band_1" in config["filters"]
        assert "eq_band_2" in config["filters"]

    @pytest.mark.asyncio
    async def test_enable_readds_eq_bands_to_pipeline(self, equalizer_service, mock_camilla_client):
        """Re-enabling must re-add the EQ bands to the pipeline."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_equalizer_enabled(False)
        result = await equalizer_service.set_equalizer_enabled(True)
        assert result is True
        assert equalizer_service._equalizer_enabled is True
        names = config["pipeline"][0]["names"]
        assert "eq_band_1" in names
        assert "eq_band_2" in names

    @pytest.mark.asyncio
    async def test_load_state_derives_enabled_false_when_bands_not_piped(self, equalizer_service, mock_camilla_client):
        """On (re)connect, enabled state must be derived from the persisted config:
        bands defined but absent from the pipeline => bypassed => enabled False."""
        config = mock_camilla_client.get_config.return_value
        config["pipeline"] = [{"type": "Filter", "channels": [0, 1], "names": []}]
        equalizer_service._equalizer_enabled = True
        await equalizer_service._load_state_from_config()
        assert equalizer_service._equalizer_enabled is False


class TestEqualizerServiceFilterTuning:
    """set_filter applies tuning only — filter_type included, pipeline membership excluded.

    A band's presence in the pipeline is owned by set_equalizer_enabled(), on a
    satellite exactly as on the server. If set_filter ever regains that power,
    tuning a band would silently un-bypass a bypassed client.
    """

    @pytest.mark.asyncio
    async def test_set_filter_applies_filter_type(self, equalizer_service, mock_camilla_client):
        """filter_type should set the Biquad band type."""
        config = mock_camilla_client.get_config.return_value
        result = await equalizer_service.set_filter("eq_band_1", gain=2.0, filter_type="Lowshelf")
        assert result is True
        assert config["filters"]["eq_band_1"]["parameters"]["type"] == "Lowshelf"

    @pytest.mark.asyncio
    async def test_set_filter_does_not_repipe_a_bypassed_band(self, equalizer_service, mock_camilla_client):
        """Tuning a band on a bypassed client must apply the gain without restoring the band."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_equalizer_enabled(False)
        assert "eq_band_1" not in config["pipeline"][0]["names"]

        result = await equalizer_service.set_filter("eq_band_1", gain=4.0)

        assert result is True
        assert config["filters"]["eq_band_1"]["parameters"]["gain"] == 4.0
        assert "eq_band_1" not in config["pipeline"][0]["names"]
        assert equalizer_service._equalizer_enabled is False

    @staticmethod
    def _pushed_band(mock_camilla_client, band="eq_band_1"):
        return mock_camilla_client.set_config.call_args.args[0]["filters"][band]["parameters"]

    @pytest.mark.asyncio
    async def test_a_band_switched_to_highpass_drops_its_gain(self, equalizer_service, mock_camilla_client):
        """CamillaDSP 4.1.3 refuses the whole config when a Lowpass or Highpass
        carries `gain` ("unknown field `gain`"), and the server sends one with
        every band, so the band must lose it here."""
        assert await equalizer_service.set_filter("eq_band_1", gain=3.0, filter_type="Highpass") is True
        assert self._pushed_band(mock_camilla_client) == {"type": "Highpass", "freq": 100, "q": 1.0}

    @pytest.mark.asyncio
    async def test_a_highpass_band_retuned_without_a_type_stays_gainless(
        self, equalizer_service, mock_camilla_client
    ):
        """The UI sends a band's gain on every slider move, with or without its type."""
        await equalizer_service.set_filter("eq_band_1", gain=3.0, filter_type="Highpass")
        assert await equalizer_service.set_filter("eq_band_1", gain=5.0, freq=120) is True
        assert "gain" not in self._pushed_band(mock_camilla_client)

    @pytest.mark.asyncio
    async def test_a_band_back_to_peaking_takes_its_gain_again(self, equalizer_service, mock_camilla_client):
        """Peaking is refused without `gain`, so switching back must restore it."""
        await equalizer_service.set_filter("eq_band_1", gain=3.0, filter_type="Highpass")
        assert await equalizer_service.set_filter("eq_band_1", gain=2.0, filter_type="Peaking") is True
        assert self._pushed_band(mock_camilla_client)["gain"] == 2.0

    @pytest.mark.asyncio
    async def test_a_batch_drops_the_gain_of_its_pass_bands(self, equalizer_service, mock_camilla_client):
        """The whole-record push (apply_record) takes the same rule as a single band."""
        result = await equalizer_service.set_filters_batch([
            {"id": "eq_band_1", "gain": 3.0, "freq": 80, "q": 0.7, "filter_type": "Lowpass"},
            {"id": "eq_band_2", "gain": 1.5, "freq": 1000, "q": 1.0, "filter_type": "Peaking"},
        ])
        assert result is True
        assert "gain" not in self._pushed_band(mock_camilla_client)
        assert self._pushed_band(mock_camilla_client, "eq_band_2")["gain"] == 1.5

        await equalizer_service.set_filters_batch([{"id": "eq_band_1", "gain": 4.0}])
        assert "gain" not in self._pushed_band(mock_camilla_client)


class TestEqualizerServiceConfigPersistence:
    """The DSP config is the satellite's only durable state.

    Three ways it used to be lost, none of them visible from the server: a write
    that never landed but answered success, a truncated file after a power cut,
    and one of two concurrent mutations dropped.
    """

    @pytest.mark.asyncio
    async def test_a_persist_failure_is_not_reported_as_success(self, equalizer_service, tmp_path):
        """A setter that could not write must answer False, so the route raises.

        The server has no other way to learn the push did nothing: the satellite
        would come back on its old EQ at the next reboot.
        """
        equalizer_service.config_file = str(tmp_path / "absent-dir" / "config.yml")

        assert await equalizer_service.set_filter("eq_band_1", gain=3.0) is False

    @pytest.mark.asyncio
    async def test_the_push_after_a_failed_save_still_writes_the_card(self, measured_daemon, tmp_path):
        """The daemon took the config, the save did not land, the server is told
        and pushes it again: the daemon reads that push as no change, and the
        card must be written all the same, or the next reboot comes back on the
        old EQ after a 200."""
        service, client = measured_daemon
        live = service.config_file
        service.config_file = str(tmp_path / "absent-dir" / "config.yml")
        assert await service.set_filter("eq_band_01", gain=3.0) is False
        assert client.set_config.await_count == 1

        service.config_file = live
        assert await service.set_filter("eq_band_01", gain=3.0) is True

        assert client.set_config.await_count == 1
        persisted = yaml.safe_load(Path(live).read_text())
        assert persisted["filters"]["eq_band_01"]["parameters"]["gain"] == 3.0

    @pytest.mark.asyncio
    async def test_the_live_config_survives_a_write_that_dies(self, equalizer_service, tmp_path):
        """New bytes must reach the live path only through the rename.

        CamillaDSP re-reads this file on the recovery path, so a truncated one is
        a room that stays silent.
        """
        await equalizer_service.set_filter("eq_band_1", gain=1.0)
        persisted = Path(equalizer_service.config_file).read_text()
        assert "eq_band_1" in persisted

        with patch("atomic_file.os.replace", side_effect=OSError("power cut")):
            result = await equalizer_service.set_filter("eq_band_1", gain=9.0)

        assert result is False
        assert Path(equalizer_service.config_file).read_text() == persisted

    @pytest.mark.asyncio
    async def test_a_push_that_changes_nothing_does_not_rewrite_the_card(self, equalizer_service):
        """Every admission re-sends the whole record, five setters in a row, and
        each one used to rewrite config.yml on the SD card although nothing had
        moved (five saves per admission, measured on both satellites)."""
        await equalizer_service.set_filter("eq_band_1", gain=3.0)
        written = Path(equalizer_service.config_file).stat().st_ino

        assert await equalizer_service.set_filter("eq_band_1", gain=3.0) is True
        assert Path(equalizer_service.config_file).stat().st_ino == written

        assert await equalizer_service.set_filter("eq_band_1", gain=4.0) is True
        assert Path(equalizer_service.config_file).stat().st_ino != written

    @pytest.mark.asyncio
    async def test_concurrent_setters_do_not_lose_a_mutation(self, tmp_path):
        """Two setters running at once must both reach the config.

        Reachable in production: the server pushes a whole record from a
        background task (the reconnection sync) while a targeted write from the
        UI lands at the same moment. Each setter reads the config, mutates its
        own corner and writes the whole document back, so without the lock the
        slower one overwrites the other with a document read before it existed.

        The client here hands out a snapshot per call, as CamillaDSP does over
        the WebSocket — the shared-dict fixture would hide the interleaving.
        """
        device = {
            "filters": {
                "eq_band_1": {
                    "type": "Biquad",
                    "parameters": {"type": "Peaking", "freq": 100, "gain": 0.0, "q": 1.0},
                },
            },
            "processors": {},
            "pipeline": [{"type": "Filter", "channels": [0, 1], "names": ["eq_band_1"]}],
        }
        client = AsyncMock()
        client.get_config.side_effect = lambda: copy.deepcopy(device)
        client.set_config = AsyncMock(
            side_effect=lambda cfg: device.update(copy.deepcopy(cfg))
        )

        with patch("services.equalizer.CamillaDspClient", return_value=client):
            from services.equalizer import EqualizerService
            service = EqualizerService(config_file=str(tmp_path / "config.yml"))
            service._client = client
            service._connected = True

            applied = await asyncio.gather(
                service.set_compressor(enabled=True, threshold=-18.0),
                service.set_filter("eq_band_1", gain=6.0),
            )
            await service.stop_connection_loop()

        assert device["filters"]["eq_band_1"]["parameters"]["gain"] == 6.0
        assert "compressor" in device["processors"]
        assert applied == [True, True]


class TestEqualizerWholeRecordPush:
    """The two setters only a whole-record push ever calls.

    `EqualizerClientProxyService.apply_record` is the single path by which a
    complete `EqualizerSettings` reaches a satellite — the live write, the
    reconnection sync and the pending crossover replay all go through it — and
    two of its five legs land here: `PUT /equalizer/filters` on
    `set_filters_batch`, `PUT /equalizer/mono` on `set_mono`. Measured
    2026-08-18: gutting both to constants left the whole satellite suite green,
    so a client that silently applied none of its EQ on reconnect would have
    reached the fleet with CI clean.
    """

    @pytest.mark.asyncio
    async def test_a_batch_applies_every_tuning_key(self, equalizer_service, mock_camilla_client):
        """The keys are the wire contract with apply_record, which sends id, gain,
        freq, q and filter_type for each band of the record."""
        config = mock_camilla_client.get_config.return_value

        result = await equalizer_service.set_filters_batch([
            {"id": "eq_band_1", "gain": 4.5, "freq": 250.0, "q": 1.4, "filter_type": "Lowshelf"},
            {"id": "eq_band_2", "gain": -3.0, "freq": 4000.0, "q": 0.8, "filter_type": "Peaking"},
        ])

        assert result is True
        assert config["filters"]["eq_band_1"]["parameters"] == {
            "type": "Lowshelf", "freq": 250.0, "gain": 4.5, "q": 1.4
        }
        assert config["filters"]["eq_band_2"]["parameters"] == {
            "type": "Peaking", "freq": 4000.0, "gain": -3.0, "q": 0.8
        }

    @pytest.mark.asyncio
    async def test_the_whole_batch_costs_one_save(self, equalizer_service, mock_camilla_client):
        """What the batch route exists for. A satellite writes its config to an SD
        card and re-pushes it to CamillaDSP on every save, so a per-band save on a
        ten-band record is ten rewrites and ten reloads for one user gesture."""
        await equalizer_service.set_filters_batch([
            {"id": "eq_band_1", "gain": 1.0},
            {"id": "eq_band_2", "gain": 2.0},
        ])

        assert mock_camilla_client.set_config.call_count == 1

    @pytest.mark.asyncio
    async def test_the_batch_reaches_the_disk(self, equalizer_service, mock_camilla_client):
        """set_active alone is the live DSP; a satellite that answered 200 without
        writing comes back on its old EQ at the next reboot, and only a second
        physical unit shows it."""
        await equalizer_service.set_filters_batch([{"id": "eq_band_1", "gain": 6.0}])

        persisted = yaml.safe_load(Path(equalizer_service.config_file).read_text())
        assert persisted["filters"]["eq_band_1"]["parameters"]["gain"] == 6.0

    @pytest.mark.asyncio
    async def test_a_band_the_config_does_not_define_is_not_created(self, equalizer_service, mock_camilla_client):
        """A stray definition would sit in filters/ doing nothing until the master
        toggle re-piped the bands it finds, and then be audible."""
        config = mock_camilla_client.get_config.return_value

        result = await equalizer_service.set_filters_batch([
            {"id": "eq_band_1", "gain": 1.0},
            {"id": "eq_band_99", "gain": 12.0},
        ])

        assert result is True
        assert "eq_band_99" not in config["filters"]
        assert config["filters"]["eq_band_1"]["parameters"]["gain"] == 1.0

    @pytest.mark.asyncio
    async def test_a_batch_does_not_repipe_a_bypassed_client(self, equalizer_service, mock_camilla_client):
        """Bands carry tuning only, on a satellite exactly as locally — the master
        toggle owns pipeline membership. If a batch regained that power, the
        reconnection sync would un-bypass every client it re-synced."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_equalizer_enabled(False)

        await equalizer_service.set_filters_batch([{"id": "eq_band_1", "gain": 5.0}])

        assert config["filters"]["eq_band_1"]["parameters"]["gain"] == 5.0
        assert "eq_band_1" not in config["pipeline"][0]["names"]
        assert equalizer_service._equalizer_enabled is False

    @pytest.mark.asyncio
    async def test_a_batch_leaves_a_band_exactly_as_a_single_push_would(
        self, equalizer_service, mock_camilla_client
    ):
        """set_filters_batch's own docstring's claim. The two paths are reached by
        different callers — a slider goes through set_filter, a reconnect through
        the batch — so a drift between them shows up as a client that tunes
        correctly under the hand and wrongly after a power cut."""
        config = mock_camilla_client.get_config.return_value

        await equalizer_service.set_filter("eq_band_1", gain=4.5, freq=250.0, q=1.4, filter_type="Lowshelf")
        after_single_push = copy.deepcopy(config["filters"]["eq_band_1"])

        await equalizer_service.set_filter("eq_band_1", gain=0.0, freq=100.0, q=1.0, filter_type="Peaking")
        await equalizer_service.set_filters_batch([
            {"id": "eq_band_1", "gain": 4.5, "freq": 250.0, "q": 1.4, "filter_type": "Lowshelf"},
        ])

        assert config["filters"]["eq_band_1"] == after_single_push


class TestEqualizerMono:
    """`PUT /equalizer/mono`, the fourth leg of apply_record.

    Mono is a Mixer step swap in the CamillaDSP pipeline, not an ALSA route: the
    satellite sums the two channels itself. A record whose mono leg does nothing
    leaves one speaker in a mono zone playing a stereo half.
    """

    @staticmethod
    def _with_mixer(mock_camilla_client, name="stereo"):
        config = mock_camilla_client.get_config.return_value
        config["pipeline"].append({"type": "Mixer", "name": name})
        return config

    @pytest.mark.asyncio
    async def test_enabling_swaps_the_pipeline_to_the_mono_mixer(self, equalizer_service, mock_camilla_client):
        config = self._with_mixer(mock_camilla_client)

        assert await equalizer_service.set_mono(True) is True

        mixer = [s for s in config["pipeline"] if s["type"] == "Mixer"]
        assert [s["name"] for s in mixer] == ["mono"]
        assert equalizer_service.mono is True

    @pytest.mark.asyncio
    async def test_disabling_swaps_it_back_to_stereo(self, equalizer_service, mock_camilla_client):
        config = self._with_mixer(mock_camilla_client, name="mono")

        assert await equalizer_service.set_mono(False) is True

        mixer = [s for s in config["pipeline"] if s["type"] == "Mixer"]
        assert [s["name"] for s in mixer] == ["stereo"]
        assert equalizer_service.mono is False

    @pytest.mark.asyncio
    async def test_mono_reaches_the_disk(self, equalizer_service, mock_camilla_client):
        """Same reason as the batch: the record has to survive a reboot."""
        self._with_mixer(mock_camilla_client)

        await equalizer_service.set_mono(True)

        persisted = yaml.safe_load(Path(equalizer_service.config_file).read_text())
        mixer = [s for s in persisted["pipeline"] if s["type"] == "Mixer"]
        assert [s["name"] for s in mixer] == ["mono"]


class TestEqualizerServiceLevelTrim:
    """The level trim is a calibration, not an effect.

    It compensates this speaker's sensitivity so every client can sit at the
    same volume, which means two things must hold on the unit: the master
    bypass must leave it alone (a bypass that unbalanced the room is a bug),
    and it must survive a reboot on the satellite's own config, since the
    server only re-pushes it when the speaker was away while it changed.
    """

    @pytest.mark.asyncio
    async def test_a_trim_is_a_gain_filter_on_both_channels(
        self, equalizer_service, mock_camilla_client
    ):
        config = mock_camilla_client.get_config.return_value

        assert await equalizer_service.set_gain(-4.5) is True

        assert config["filters"]["gain_trim"]["type"] == "Gain"
        assert config["filters"]["gain_trim"]["parameters"]["gain"] == -4.5
        step = next(s for s in config["pipeline"] if s["type"] == "Filter")
        assert "gain_trim" in step["names"]
        assert equalizer_service.gain_db == -4.5

    @pytest.mark.asyncio
    async def test_a_trim_of_zero_leaves_no_filter_behind(
        self, equalizer_service, mock_camilla_client
    ):
        """An untrimmed speaker gets the config it always had — no 0 dB stage."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_gain(-4.5)

        assert await equalizer_service.set_gain(0.0) is True

        assert "gain_trim" not in config["filters"]
        step = next(s for s in config["pipeline"] if s["type"] == "Filter")
        assert "gain_trim" not in step["names"]

    @pytest.mark.asyncio
    async def test_an_unchanged_trim_does_not_reload_the_pipeline(
        self, equalizer_service, mock_camilla_client
    ):
        """The server re-pushes the trim on every admission, and applying a
        config restarts CamillaDSP's processing — so a push that changes nothing
        must reach the daemon not at all."""
        await equalizer_service.set_gain(-4.5)
        mock_camilla_client.set_config.reset_mock()

        assert await equalizer_service.set_gain(-4.5) is True

        mock_camilla_client.set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_master_bypass_does_not_strip_the_trim(
        self, equalizer_service, mock_camilla_client
    ):
        """Bypassing the equalizer must not unbalance the room: the trim is not
        an effect, and it is named apart from eq_band_*/loudness_*/compressor
        precisely so the bypass cannot reach it."""
        config = mock_camilla_client.get_config.return_value
        await equalizer_service.set_gain(-4.5)

        await equalizer_service.set_equalizer_enabled(False)

        assert config["filters"]["gain_trim"]["parameters"]["gain"] == -4.5
        step = next(s for s in config["pipeline"] if s["type"] == "Filter")
        assert "gain_trim" in step["names"]
        assert "eq_band_1" not in step["names"]  # the bypass did happen

    @pytest.mark.asyncio
    async def test_the_trim_is_read_back_from_the_persisted_config(
        self, equalizer_service, mock_camilla_client
    ):
        """On (re)connect the cache is rebuilt from the config CamillaDSP
        reloaded, so the satellite reports the trim it is actually applying."""
        config = mock_camilla_client.get_config.return_value
        config["filters"]["gain_trim"] = {
            "type": "Gain",
            "parameters": {"gain": 6.0, "inverted": False, "mute": False},
        }

        await equalizer_service._load_state_from_config()

        assert equalizer_service.gain_db == 6.0

    @pytest.mark.asyncio
    async def test_a_positive_trim_never_enters_the_pipeline(
        self, equalizer_service, mock_camilla_client
    ):
        """A trim above unity is a gain stage the headroom reserve never covers:
        Bureau at +8 dB clipped as soon as the fader passed -8 dB."""
        config = mock_camilla_client.get_config.return_value

        assert await equalizer_service.set_gain(8.0) is True

        assert "gain_trim" not in config["filters"]
        step = next(s for s in config["pipeline"] if s["type"] == "Filter")
        assert "gain_trim" not in step["names"]

    @pytest.mark.asyncio
    async def test_a_stored_positive_trim_is_taken_out_when_pushed_again(
        self, equalizer_service, mock_camilla_client
    ):
        """Bureau's own config already holds +8 dB, and the server pushes the
        same +8 again at every admission: that push is what has to remove it."""
        config = mock_camilla_client.get_config.return_value
        config["filters"]["gain_trim"] = {
            "type": "Gain",
            "parameters": {"gain": 8.0, "inverted": False, "mute": False},
        }
        step = next(s for s in config["pipeline"] if s["type"] == "Filter")
        step["names"].append("gain_trim")

        assert await equalizer_service.set_gain(8.0) is True

        assert "gain_trim" not in config["filters"]
        assert all("gain_trim" not in s.get("names", []) for s in config["pipeline"])

    @pytest.mark.asyncio
    async def test_the_trim_reaches_the_disk(self, equalizer_service, mock_camilla_client):
        """The server re-pushes a trim only when it changed while the speaker was
        away — a reboot recovers it from the satellite's own config or not at all."""
        await equalizer_service.set_gain(-4.5)

        persisted = yaml.safe_load(Path(equalizer_service.config_file).read_text())
        assert persisted["filters"]["gain_trim"]["parameters"]["gain"] == -4.5


def _as_camilladsp_returns(config):
    """`config` as GetConfigJson hands it back — measured on CamillaDSP 4.1.3, 2026-11-07.

    Every filter parameter that is a number comes back a float (`freq: 31` is
    `31.0`), a Gain stage gains `scale: null`, and each filter and pipeline step
    carries its unset optional keys as null.
    """
    config = copy.deepcopy(config)
    for definition in (config.get("filters") or {}).values():
        definition.setdefault("description", None)
        params = definition.get("parameters", {})
        for key, value in params.items():
            if isinstance(value, int) and not isinstance(value, bool):
                params[key] = float(value)
        if definition.get("type") == "Gain":
            params.setdefault("scale", None)
    for step in config.get("pipeline") or []:
        step.setdefault("description", None)
        step.setdefault("bypassed", None)
    return config


@pytest.fixture
def measured_daemon(tmp_path):
    """An EqualizerService over a daemon that answers as CamillaDSP was measured
    to (`_as_camilladsp_returns`): every GetConfigJson a fresh document, never
    the object the last SetConfigJson handed over. Returns (service, client)."""
    from services.equalizer import EqualizerService

    daemon = {"config": _as_camilladsp_returns(yaml.safe_load(SHIPPED_CONFIG.read_text()))}
    client = AsyncMock()
    client.get_config.side_effect = lambda: copy.deepcopy(daemon["config"])

    async def set_config(config):
        daemon["config"] = _as_camilladsp_returns(config)
    client.set_config.side_effect = set_config

    service = EqualizerService(config_file=str(tmp_path / "config.yml"))
    service._client = client
    service._connected = True
    return service, client


class TestEqualizerAdmissionPersistence:
    """An admission re-sends the whole DSP state, and the SD card pays per save.

    The server's admission (`_sync_reconnecting_client_volume`) sends, in this
    order: the record through `apply_record` (filters, compressor, loudness,
    mono, enabled), the level trim, then the crossover and the lowpass. Measured
    2026-11-07 with only byte-identical YAML skipped: Canapé (bands boosted, so
    a headroom stage) saved config.yml 3 times per admission, Bureau (flat) 2,
    for admissions that changed nothing.
    """

    BAND_FREQS = (31, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)

    def _admission(self, gains, headroom_db, mono, crossover=False):
        """The requests one admission makes, with the JSON the server sends:
        `EqFilter.frequency` is an int, and `filters` is a `List[dict]` the
        route hands over untouched."""
        filters = {
            "filters": [
                {"id": f"eq_band_{i:02d}", "gain": gain, "freq": freq, "q": 1.41,
                 "filter_type": "Peaking"}
                for i, (freq, gain) in enumerate(zip(self.BAND_FREQS, gains))
            ],
            "headroom_db": headroom_db,
        }
        return [
            ("/equalizer/filters", filters),
            ("/equalizer/compressor", {"enabled": False, "threshold": -20.0, "ratio": 4.0,
                                       "attack": 10.0, "release": 100.0, "makeup_gain": 0.0}),
            ("/equalizer/loudness", {"enabled": False, "high_boost": 5.0, "low_boost": 8.0,
                                     "reference_level": -20.0}),
            ("/equalizer/mono", {"enabled": mono}),
            ("/equalizer/enabled", {"enabled": True}),
            ("/equalizer/gain", {"gain_db": 0.0}),
            ("/equalizer/crossover", {"enabled": crossover, "frequency": 80.0, "q": 0.707}),
            ("/equalizer/lowpass", {"enabled": False, "frequency": 80.0, "q": 0.707}),
        ]

    def _count_saves(self, tmp_path, admissions):
        """The config.yml renames each of `admissions` cost (`_replay`)."""
        return [saves for saves, _ in self._replay(tmp_path, admissions)]

    def _replay(self, tmp_path, admissions):
        """Replay `admissions` through the routes against a daemon that answers
        as CamillaDSP does, returning what each one cost: (config.yml renames,
        SetConfigJson calls)."""
        import os

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routes import create_equalizer_router
        from services.equalizer import EqualizerService

        tmp_path.mkdir()
        daemon = {"config": _as_camilladsp_returns(yaml.safe_load(SHIPPED_CONFIG.read_text()))}
        client = AsyncMock()
        client.get_config.side_effect = lambda: copy.deepcopy(daemon["config"])

        async def set_config(config):
            daemon["config"] = _as_camilladsp_returns(config)
        client.set_config.side_effect = set_config

        service = EqualizerService(config_file=str(tmp_path / "config.yml"))
        service._client = client
        service._connected = True
        app = FastAPI()
        app.include_router(create_equalizer_router(service))

        costs = []
        with TestClient(app) as http, \
                patch("atomic_file.os.replace", side_effect=os.replace) as rename:
            for admission in admissions:
                before = rename.call_count, client.set_config.await_count
                for path, body in admission:
                    assert http.put(path, json=body).status_code == 200, path
                costs.append((rename.call_count - before[0], client.set_config.await_count - before[1]))
        return costs

    def test_an_admission_that_changes_nothing_writes_nothing(self, tmp_path):
        """Canapé's record (boosted bands, so a headroom stage, mono on) and
        Bureau's (flat), each admitted three times: the first one brings the
        unit to its record, the next two must leave the card alone."""
        canape = self._admission([3.0, 2.5, 1.5, 0.0, 0.0, 0.0, 0.5, 2.0, 2.5, 3.0], -3.6, True)
        bureau = self._admission([0.0] * 10, 0.0, False)

        assert self._count_saves(tmp_path / "canape", [canape] * 3)[1:] == [0, 0]
        assert self._count_saves(tmp_path / "bureau", [bureau] * 3)[1:] == [0, 0]

    def test_an_admission_that_changes_nothing_reloads_nothing(self, tmp_path):
        """Each of the eight setters an admission goes through reloads the
        daemon's pipeline only for a config it does not already run. Compared
        with the daemon's own answer, which carries every unset key as null:
        five setters compared nothing and reloaded on every admission, and the
        crossover's guard compared those nulls, so a zone member's highpass
        reloaded on every admission too."""
        canape = self._admission(
            [3.0, 2.5, 1.5, 0.0, 0.0, 0.0, 0.5, 2.0, 2.5, 3.0], -3.6, True, crossover=True
        )
        bureau = self._admission([0.0] * 10, 0.0, False)

        for name, record in (("canape", canape), ("bureau", bureau)):
            reloads = [reloads for _, reloads in self._replay(tmp_path / name, [record] * 3)]
            assert reloads[0] >= 1, f"{name}: the first admission brought nothing to the daemon"
            assert reloads[1:] == [0, 0], f"{name}: SetConfigJson per admission {reloads}"

    def test_an_admission_that_changes_one_band_writes_once(self, tmp_path):
        """A band moved while the speaker was away is one change, and one save."""
        before = self._admission([3.0, 2.5, 1.5, 0.0, 0.0, 0.0, 0.5, 2.0, 2.5, 3.0], -3.6, True)
        after = self._admission([3.0, 2.5, 1.5, 0.0, 4.0, 0.0, 0.5, 2.0, 2.5, 3.0], -4.1, True)

        assert self._count_saves(tmp_path / "unit", [before, after])[1] == 1
