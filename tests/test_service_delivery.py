import json
import zipfile

from service_fixtures import COMMAND, CUSTOMER, KEYS, token

from pdt import service, service_runner
from pdt.service_delivery import Schedule
from pdt.utils import autoidm


def test_the_answer_sets_the_timers():
    schedule = Schedule()
    schedule.apply({"poll_seconds": 5, "checkin_seconds": None, "min_checkin_seconds": "x"})
    assert (schedule.poll_seconds, schedule.checkin_seconds) == (5, 900)
    assert schedule.min_checkin_seconds == 10


def test_changes_in_the_minimum_interval_give_one_check_in_at_its_end():
    schedule = Schedule()
    schedule.checkin_done(1000.0, False)
    schedule.doorbell_read(200, 1001.0)
    schedule.doorbell_read(200, 1002.0)
    assert not schedule.checkin_due(1005.0)
    assert schedule.checkin_due(1010.0)
    schedule.checkin_done(1010.0, False)
    assert not schedule.checkin_due(1030.0)
    assert schedule.checkin_due(1010.0 + 900)


def test_a_404_doorbell_asks_for_nothing_and_a_403_asks_for_a_check_in():
    schedule = Schedule()
    schedule.checkin_done(0.0, False)
    schedule.doorbell_read(404, 1.0)
    assert not schedule.wanted
    schedule.doorbell_read(403, 2.0)
    assert schedule.wanted


def test_failed_check_ins_wait_longer_each_time():
    schedule = Schedule()
    schedule.checkin_failed(0.0)
    first = schedule.retry_at
    schedule.checkin_failed(0.0)
    schedule.checkin_failed(0.0)
    assert 0 < first <= 2 and schedule.retry_at >= 4
    assert schedule.wanted


def test_write_event_keeps_a_requester_on_one_line(monkeypatch):
    lines = []
    monkeypatch.setattr(service_runner, "write_log_line", lambda line, event_id: lines.append(line))
    service_runner.write_event(COMMAND, "claimed", "list", "a@example.com\nfact=result\x1b", None)
    assert lines == [f"command={COMMAND} fact=claimed operation=list "
                     "requested_by=a@example.com?fact=result? outcome=-"]


def test_the_first_command_keys_come_from_the_check_in_and_never_replace_held_ones(tmp_path):
    keys_file = tmp_path / f"{CUSTOMER}.json"
    keys_file.write_text(json.dumps({"customer_id": CUSTOMER, "command_keys": []}))
    served = service.Served(CUSTOMER, None, [], 0, keys_file=keys_file)
    service.first_keys(served, {"command_keys": KEYS, "command_keys_version": 1})
    assert (served.keys, served.keys_version) == (KEYS, 1)
    assert json.loads(keys_file.read_text()) == {
        "customer_id": CUSTOMER, "command_keys": KEYS, "command_keys_version": 1}
    other = [{"kid": "key-9", "pem": "other"}]
    service.first_keys(served, {"command_keys": other, "command_keys_version": 9})
    assert (served.keys, served.keys_version) == (KEYS, 1)
