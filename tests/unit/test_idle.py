from controlplane.events import Events
from controlplane.idle import IdleStop


class Payments:
    def __init__(self, running=True):
        self.running, self.stops = running, 0

    def stop(self):
        self.stops += 1
        self.running = False


def make(minutes=30, running=True):
    now = [0.0]
    payments, events = Payments(running), Events()
    return IdleStop(payments, events, minutes=minutes, clock=lambda: now[0]), payments, events, now


def test_payments_stop_once_nobody_has_been_at_the_stage_for_the_time_set():
    idle, payments, events, now = make(30)
    now[0] = 30 * 60 - 1
    assert idle.tick() is False and payments.running and events.recent() == []
    now[0] = 30 * 60
    assert idle.tick() is True and payments.stops == 1
    said = events.recent()[-1]
    assert (said["text"], said["level"]) == ("Payments stopped: nobody has had the stage open for 30 minutes", "warn")
    now[0] = 3 * 3600
    assert idle.tick() is False and payments.stops == 1 and len(events.recent()) == 1  # said once, done once


def test_a_page_that_is_open_keeps_them_running_and_the_time_counts_from_when_it_closed():
    idle, payments, _, now = make(30)
    for minute in range(1, 181):
        now[0] = minute * 60.0
        idle.seen()
        assert idle.tick() is False
    now[0] += 30 * 60 - 1
    assert idle.tick() is False and payments.running
    now[0] += 1
    assert idle.tick() is True and not payments.running


def test_nothing_is_stopped_or_said_while_payments_are_not_running():
    idle, payments, events, now = make(30, running=False)
    now[0] = 86400.0
    assert idle.tick() is False and payments.stops == 0 and events.recent() == []


def test_without_the_setting_payments_are_never_stopped():
    idle, payments, _, now = make(None)
    now[0] = 30 * 86400.0
    assert idle.tick() is False and payments.running


def test_one_minute_is_said_as_one_minute():
    idle, _, events, now = make(1)
    now[0] = 60.0
    assert idle.tick() is True
    assert events.recent()[-1]["text"] == "Payments stopped: nobody has had the stage open for 1 minute"
