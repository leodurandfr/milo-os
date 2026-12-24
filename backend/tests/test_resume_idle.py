# backend/tests/test_resume_idle.py
"""`resume.idle`: what was playing is put away once the auto-stop delay has
passed, paused or stopped, and can still be played again.

The browser sources close their player on it, so it has to be on the state: a
page opened or reloaded after the delay reads the same answer as one that was
there. Driven through the simulated mpv rigs and a real state machine.
"""
import pytest

from backend.tests.golden.test_wire_podcast import EPISODE_A
from backend.tests.golden.test_wire_radio import FIP
from backend.tests.test_mpv_sessions import LibraryRig, PodcastRig, RadioRig

# Short enough to pass inside the step that starts it, and never within a test.
AT_ONCE = {"audio.auto_stop_delay": 1}
NEVER_HERE = {"audio.auto_stop_delay": 9999}
OFF = {"audio.auto_stop_delay": 0}


async def _stopped_radio(monkeypatch, settings):
    radio = RadioRig(monkeypatch, settings=settings)
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()
    await radio.command("stop")
    return radio


async def test_a_long_pause_puts_the_queue_away_and_play_brings_it_back(monkeypatch):
    """Breaks: the player stays up for 12 h, or the remote's play finds nothing."""
    library = LibraryRig(monkeypatch, settings=AT_ONCE)
    await library.select()
    await library.play_album()
    await library.tick()
    await library.command("pause")

    assert library.state()["session"] is None
    assert library.state()["resume"]["idle"] is True
    assert "resume" in library.state()["controls"]

    result = await library.command("resume")

    assert result["success"] is True
    assert library.state()["session"] is not None


async def test_a_long_pause_puts_the_episode_away(monkeypatch):
    podcast = PodcastRig(monkeypatch, settings=AT_ONCE)
    await podcast.select()
    await podcast.play(EPISODE_A)
    await podcast.tick()
    await podcast.command("pause")

    assert podcast.state()["session"] is None
    assert podcast.state()["resume"]["idle"] is True


async def test_a_stopped_station_is_put_away_after_the_same_delay(monkeypatch):
    """Radio has no pause: its stop ends the session at once, so nothing but
    the resume point is left to count the delay. Breaks: the setting's
    "silence" closes every player but the radio's."""
    radio = await _stopped_radio(monkeypatch, AT_ONCE)
    await radio.tick()

    assert radio.state()["resume"]["idle"] is True
    assert "resume_playback" in radio.state()["controls"]


@pytest.mark.parametrize("settings", [NEVER_HERE, OFF], ids=["short of the delay", "auto-stop off"])
async def test_a_stopped_station_stays_on_screen(monkeypatch, settings):
    """Breaks: a stop closes the player under the finger that pressed it, or
    turning auto-stop off does not keep the player."""
    radio = await _stopped_radio(monkeypatch, settings)
    await radio.tick()

    assert radio.state()["resume"]["idle"] is False


async def test_a_new_delay_applies_to_the_station_on_screen(monkeypatch):
    """Breaks: a delay shortened in Settings waits for the next stop."""
    radio = await _stopped_radio(monkeypatch, OFF)
    assert radio.state()["resume"]["idle"] is False

    radio.settings.get_setting.side_effect = lambda key: AT_ONCE.get(key)
    await radio.source.reload_auto_stop_config()
    await radio.tick()

    assert radio.state()["resume"]["idle"] is True


async def test_a_station_played_again_is_not_put_away_by_the_old_delay(monkeypatch):
    """Breaks: the delay of the previous stop runs into the next one."""
    radio = await _stopped_radio(monkeypatch, NEVER_HERE)
    assert radio.source._timer_armed("resume_idle")

    await radio.command("resume_playback")

    assert radio.state()["session"] is not None
    assert not radio.source._timer_armed("resume_idle")


async def test_a_source_left_no_longer_counts(monkeypatch):
    """Away, only `audio.resume_window` counts. Breaks: a source that is not on
    screen publishes over the one that is, or comes back already put away."""
    radio = await _stopped_radio(monkeypatch, NEVER_HERE)
    await radio.leave()
    assert not radio.source._timer_armed("resume_idle")

    await radio.select()

    assert radio.state()["resume"]["idle"] is False
    assert radio.source._timer_armed("resume_idle")
