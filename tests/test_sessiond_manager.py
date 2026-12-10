"""Unit tests for the instance manager: admission, start, spares, transitions, stops and re-adoption,
on fake processes, a fake Selkies and a fake clock, with the real profile on a temporary file system."""

from __future__ import annotations

import json
import threading
import unittest
from datetime import timedelta

from test_sessiond_support import FakeLauncher, ManagerWorld, wait_until  # first: it puts the package on sys.path
from sessiond.cgroup import MIB, MemoryProbeError
from sessiond.clock import iso_utc
from sessiond.instances import (TOMBSTONE_RETENTION_SECONDS, Created, LimitReached, MemoryShort, Reason,
                                ShuttingDown, StartFailed, StateRecord, StateRecordError, StopAnswer)
from sessiond.processes import CloseOutcome, CloseResult, SpawnError, Sweep
from sessiond.selkies import SelkiesError

ID = "0123456789abcdef0123456789abcdef"
INSTANCE_VIEW = {"id", "state", "reason", "created_at", "last_attached_at", "pages", "spare", "open_scores",
                 "shared_scores", "new_score_open", "problems"}
ENDED_VIEW = {"id", "state", "reason", "description", "ended_at", "rescued", "unknown_entries", "problems",
              "kept_data_dir", "log"}
GRACEFUL = [("close", 15), ("TERM",), ("KILL",), ("sweep",), ("release",)]


class Start(unittest.TestCase):
    def test_new_tab_gets_an_instance_once_it_is_ready(self) -> None:
        world = ManagerWorld(self)
        thread, result = world.request()
        wait_until(lambda: world.ids("STARTING"), "the request to be accepted")
        [instance_id] = world.ids()
        world.manager.tick()
        directory = world.layout.runtime_dir(instance_id)
        self.assertEqual(world.processes.of(instance_id), [("spawn", directory)])
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["print", "seqemu", "state.json", "tmp", "xdg"])
        self.assertTrue(world.layout.seed_manifest(instance_id).exists())
        self.assertNotIn("outcome", result)
        world.manager.tick()
        self.assertEqual(world.outcome(thread, result), Created(instance_id))
        view = world.manager.describe(instance_id)
        self.assertEqual(set(view), INSTANCE_VIEW)
        self.assertEqual((view["state"], view["spare"], view["pages"], view["last_attached_at"]),
                         ("READY", False, 0, None))
        self.assertEqual(view["created_at"], iso_utc(world.clock.now()))
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] STARTING -> READY"))
        record = StateRecord.load(world.layout.state_record(instance_id), instance_id)
        self.assertEqual((record.state.value, record.pid, record.start_time), ("READY", 4001, 777))

    def test_starts_are_serialised(self) -> None:
        world = ManagerWorld(self)
        first = world.request()
        wait_until(lambda: len(world.ids()) == 1, "the first request")
        second = world.request()
        wait_until(lambda: len(world.ids()) == 2, "the second request")
        spawns = lambda: [event for event in world.processes.events if event[0] == "spawn"]  # noqa: E731
        world.manager.tick()
        self.assertEqual(len(spawns()), 1)
        world.manager.tick()  # the first is ready; only now may the second start
        self.assertEqual(len(spawns()), 1)
        first_id = world.outcome(*first).id
        world.manager.tick()
        self.assertEqual(len(spawns()), 2)
        world.manager.tick()
        second_id = world.outcome(*second).id
        self.assertEqual([event[1] for event in spawns()], [first_id, second_id])

    def test_start_timeout(self) -> None:
        world = ManagerWorld(self)
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        [instance_id] = world.ids()
        world.selkies.down.add(instance_id)
        world.manager.tick()
        world.write_instance_log(instance_id, ["selkies: starting", "Xvfb: cannot open display"])
        world.poll(59)
        self.assertEqual(world.state(instance_id), "STARTING")
        world.poll(1)
        outcome = world.outcome(thread, result)
        self.assertEqual(outcome, StartFailed(
            Reason.START_FAILED,
            "MuseScore could not start: it was not ready within 60s (last check: connection refused).",
            "selkies: starting\nXvfb: cannot open display"))
        ended = world.wait_ended(instance_id)
        self.assertEqual(ended["log"], ["selkies: starting", "Xvfb: cannot open display"])
        self.assertEqual(world.processes.of(instance_id)[1:], [("KILL",), ("sweep",), ("release",)])
        self.assertFalse(world.layout.runtime_dir(instance_id).exists())
        self.assertFalse(world.layout.state_dir(instance_id).exists())

    def test_launcher_exit_while_starting(self) -> None:
        world = ManagerWorld(self)
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        world.manager.tick()
        [instance_id] = world.ids()
        world.processes.launchers[instance_id].alive = False
        world.manager.tick()
        outcome = world.outcome(thread, result)
        self.assertEqual(outcome.description,
                         "MuseScore could not start: its launcher exited with status 1 before MuseScore was ready.")
        self.assertEqual(world.wait_ended(instance_id)["reason"], "start-failed")

    def test_launcher_that_cannot_be_spawned(self) -> None:
        world = ManagerWorld(self)
        world.processes.spawn_error = SpawnError("cannot run /usr/local/bin/musescore-web-instance: denied")
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        [instance_id] = world.ids()
        world.manager.tick()
        outcome = world.outcome(thread, result)
        self.assertIn("it could not be launched (cannot run /usr/local/bin/musescore-web-instance: denied)",
                      outcome.description)
        world.wait_ended(instance_id)
        self.assertEqual([event[0] for event in world.processes.of(instance_id)], ["spawn", "sweep"])
        self.assertFalse(world.layout.runtime_dir(instance_id).exists())
        self.assertFalse(world.layout.state_dir(instance_id).exists())

    def test_limit(self) -> None:
        world = ManagerWorld(self, max_instances=2)
        first, second = world.start(), world.start()
        outcome = world.manager.request_instance()
        self.assertIsInstance(outcome, LimitReached)
        self.assertEqual(outcome.limit, 2)
        self.assertEqual(sorted(view["id"] for view in outcome.instances), sorted([first, second]))
        self.assertEqual(len([event for event in world.processes.events if event[0] == "spawn"]), 2)


class MemoryAdmission(unittest.TestCase):
    def test_refused_without_memory(self) -> None:
        world = ManagerWorld(self)
        world.memory.available = 512 * MIB
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        [instance_id] = world.ids()
        world.manager.tick()
        self.assertEqual(world.outcome(thread, result), MemoryShort(available_mb=512, required_mb=1024))
        self.assertEqual(world.processes.events, [])
        self.assertIsNone(world.manager.describe(instance_id))
        self.assertFalse(world.layout.runtime_dir(instance_id).exists())

    def test_exactly_enough(self) -> None:
        world = ManagerWorld(self)
        world.memory.available = 1024 * MIB
        self.assertTrue(world.start())

    def test_no_memory_limit(self) -> None:
        world = ManagerWorld(self)
        world.memory.available = None
        self.assertTrue(world.start())

    def test_unreadable_memory_fails_the_start(self) -> None:
        world = ManagerWorld(self)
        world.memory.error = MemoryProbeError("cannot read /sys/fs/cgroup/memory.current")
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        world.manager.tick()
        self.assertIn("the container's memory use cannot be read", world.outcome(thread, result).description)


class Spares(unittest.TestCase):
    def test_spare_handed_over_and_replaced(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        spare = world.ready_spare()
        self.assertEqual(world.manager.request_instance(), Created(spare), "no wait for a ready spare")
        self.assertFalse(world.manager.describe(spare)["spare"])
        [replacement] = [view for view in world.manager.instances() if view["id"] != spare]
        self.assertEqual((replacement["state"], replacement["spare"]), ("STARTING", True))
        self.assertTrue(world.log.matching("spare handed over to a new tab"))

    def test_spares_never_time_out_waiting_for_a_tab(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        spare = world.ready_spare()
        world.poll(3600)
        self.assertEqual(world.state(spare), "READY")

    def test_attach_timeout_counts_from_the_hand_over(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        spare = world.ready_spare()
        world.poll(600)
        world.manager.request_instance()
        world.poll(119)
        self.assertEqual(world.state(spare), "READY")
        world.poll(1)
        self.assertEqual(world.wait_ended(spare)["reason"], "never-attached")

    def test_starting_spare_is_claimed(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        world.manager.tick()
        [spare] = world.ids("STARTING")
        thread, result = world.request()
        wait_until(lambda: len(world.ids()) == 2, "a new spare for the next tab")
        world.manager.tick()
        world.manager.tick()
        self.assertEqual(world.outcome(thread, result), Created(spare))
        self.assertTrue(world.log.matching("spare claimed by a new tab while it starts"))

    def test_spares_count_toward_the_limit(self) -> None:
        world = ManagerWorld(self, max_instances=2, spare_instances=1)
        world.ready_spare()
        world.manager.request_instance()
        world.ready_spare()
        world.manager.request_instance()
        world.manager.tick()
        self.assertEqual(len(world.ids()), 2)
        self.assertFalse(any(view["spare"] for view in world.manager.instances()))
        self.assertIsInstance(world.manager.request_instance(), LimitReached)

    def test_spare_held_back_while_memory_is_short(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        world.memory.available = 100 * MIB
        world.manager.tick()
        world.manager.tick()
        self.assertEqual(world.ids(), [])
        self.assertEqual(len(world.log.matching("spare instance not started: 100 MiB of memory available")), 1)
        world.memory.available = None
        world.manager.tick()
        self.assertEqual(len(world.ids()), 1)


class Transitions(unittest.TestCase):
    def attached(self, world: ManagerWorld) -> str:
        instance_id = world.start()
        world.selkies.pages[instance_id] = 1
        world.poll()
        self.assertEqual(world.state(instance_id), "ATTACHED")
        return instance_id

    def test_attach_detach_attach(self) -> None:
        world = ManagerWorld(self)
        instance_id = self.attached(world)
        view = world.manager.describe(instance_id)
        self.assertEqual((view["pages"], view["last_attached_at"]), (1, iso_utc(world.clock.now())))
        world.selkies.pages[instance_id] = 0
        world.poll()
        self.assertEqual(world.state(instance_id), "DETACHED")
        world.selkies.pages[instance_id] = 2
        world.poll()
        self.assertEqual(world.state(instance_id), "ATTACHED")
        self.assertEqual(world.manager.describe(instance_id)["pages"], 2)
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] READY -> ATTACHED (1 page)"))
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] ATTACHED -> DETACHED (no page)"))
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] DETACHED -> ATTACHED (2 pages)"))

    def test_detached_grace(self) -> None:
        world = ManagerWorld(self)
        instance_id = self.attached(world)
        world.selkies.pages[instance_id] = 0
        world.poll()
        world.poll(1795)
        self.assertEqual(world.state(instance_id), "DETACHED")
        world.poll(5)
        ended = world.wait_ended(instance_id)
        self.assertEqual((ended["reason"], ended["description"]),
                         ("idle", "It was closed because no browser tab had it open for 30m."))
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] DETACHED -> STOPPING (idle 30m)"))
        self.assertTrue(world.log.matching(f"[msw {instance_id[:8]}] STOPPING -> ENDED (idle)"))
        self.assertEqual(world.processes.of(instance_id)[1:], GRACEFUL)

    def test_a_page_back_just_before_the_grace_ends_counts(self) -> None:
        world = ManagerWorld(self)
        instance_id = self.attached(world)
        world.selkies.pages[instance_id] = 0
        world.poll()
        world.poll(1799)
        world.selkies.pages[instance_id] = 1
        world.poll(1)  # no poll is due yet, but the grace ends: the pages are read first
        self.assertEqual(world.state(instance_id), "ATTACHED")

    def test_never_attached(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.poll(119)
        self.assertEqual(world.state(instance_id), "READY")
        world.poll(1)
        ended = world.wait_ended(instance_id)
        self.assertEqual(ended["reason"], "never-attached")
        self.assertEqual(ended["description"],
                         "It was closed because no browser tab opened it within 2m of its start.")

    def test_crash(self) -> None:
        world = ManagerWorld(self)
        instance_id = self.attached(world)
        world.processes.launchers[instance_id].alive = False
        world.manager.tick()
        ended = world.wait_ended(instance_id)
        self.assertEqual((ended["reason"], ended["description"]),
                         ("crashed", "This MuseScore stopped unexpectedly: its launcher exited with status 1."))
        self.assertEqual(world.processes.of(instance_id)[1:], [("KILL",), ("sweep",), ("release",)])

    def test_unreadable_pages_change_nothing(self) -> None:
        world = ManagerWorld(self)
        instance_id = self.attached(world)
        world.selkies.pages[instance_id] = SelkiesError("GET /s/x/api/sessions answered HTTP 500")
        world.poll()
        world.poll()
        view = world.manager.describe(instance_id)
        self.assertEqual((view["state"], view["pages"]), ("ATTACHED", 1))
        self.assertEqual(view["problems"], ["its pages cannot be counted: GET /s/x/api/sessions answered HTTP 500"])
        self.assertEqual(len(world.log.matching("its pages cannot be counted")), 1, "logged once, not every poll")
        world.selkies.pages[instance_id] = 0
        world.poll()
        self.assertEqual(world.manager.describe(instance_id)["problems"], [])
        self.assertEqual(world.state(instance_id), "DETACHED")
        self.assertTrue(world.log.matching("its pages can be counted again"))

    def test_open_and_shared_scores(self) -> None:
        world = ManagerWorld(self)
        first, second = world.start(), world.start()
        new_score = (world.layout.user_app_data(first) / "new_project.mscz").as_posix()
        world.write_session(first, ["/scores/song.mscz", new_score])
        world.write_session(second, ["/scores/song.mscz", "/scores/other.mscz"])
        world.poll()
        one, two = world.manager.describe(first), world.manager.describe(second)
        self.assertEqual((one["open_scores"], one["new_score_open"], one["shared_scores"]),
                         (["/scores/song.mscz"], True, ["/scores/song.mscz"]))
        self.assertEqual((two["open_scores"], two["new_score_open"], two["shared_scores"]),
                         (["/scores/song.mscz", "/scores/other.mscz"], False, ["/scores/song.mscz"]))
        (world.layout.user_app_data(second) / "session" / "session.json").write_text('["/scores/so')
        world.poll()
        two = world.manager.describe(second)
        self.assertEqual(two["open_scores"], ["/scores/song.mscz", "/scores/other.mscz"], "the last good reading")
        self.assertEqual(len(two["problems"]), 1)
        self.assertTrue(two["problems"][0].startswith("its session file does not parse"))


class UserClose(unittest.TestCase):
    def test_close(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.close_gate = threading.Event()
        self.assertIs(world.manager.request_stop(instance_id), StopAnswer.STOPPING)
        self.assertEqual(world.state(instance_id), "STOPPING")
        self.assertIs(world.manager.request_stop(instance_id), StopAnswer.STOPPING)
        world.processes.close_gate.set()
        ended = world.wait_ended(instance_id)
        self.assertEqual((ended["reason"], ended["description"]),
                         ("user-closed", "It was closed from the list of running MuseScores."))
        self.assertEqual(set(ended), ENDED_VIEW)
        self.assertIs(world.manager.request_stop(instance_id), StopAnswer.ENDED)
        self.assertIs(world.manager.request_stop(ID), StopAnswer.UNKNOWN)
        self.assertEqual(world.processes.of(instance_id)[1:], GRACEFUL)
        self.assertNotIn(instance_id, world.ids())

    def test_close_while_waiting_to_start(self) -> None:
        world = ManagerWorld(self)
        world.request()
        wait_until(lambda: len(world.ids()) == 1, "the first request")
        thread, result = world.request()
        wait_until(lambda: len(world.ids()) == 2, "the second request")
        world.manager.tick()
        [waiting] = [view["id"] for view in world.manager.instances() if not world.processes.of(view["id"])]
        world.manager.request_stop(waiting)
        outcome = world.outcome(thread, result)
        self.assertEqual((outcome.reason, outcome.description),
                         (Reason.USER_CLOSED, "It was closed from the list of running MuseScores."))
        world.wait_ended(waiting)
        self.assertEqual(world.processes.of(waiting), [("sweep",)])

    def test_close_while_its_launcher_is_spawned(self) -> None:
        world = ManagerWorld(self)
        world.processes.spawn_gate = threading.Event()
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        [instance_id] = world.ids()
        ticker = threading.Thread(target=world.manager.tick)
        ticker.start()
        wait_until(lambda: world.processes.events, "the spawn to begin")
        self.assertIs(world.manager.request_stop(instance_id), StopAnswer.STOPPING)
        world.processes.spawn_gate.set()
        ticker.join(10)
        self.assertEqual(world.outcome(thread, result).reason, Reason.USER_CLOSED)
        world.wait_ended(instance_id)
        self.assertEqual(world.processes.of(instance_id)[1:], [("KILL",), ("sweep",), ("release",)])


class StopSequence(unittest.TestCase):
    def test_launcher_ignoring_sigterm_is_killed(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.launchers[instance_id].ends_on = {"KILL"}
        world.manager.request_stop(instance_id)
        world.wait_ended(instance_id)
        self.assertEqual(world.processes.of(instance_id)[1:], GRACEFUL)
        self.assertTrue(world.log.matching("its launcher was still running 20s after SIGTERM"))

    def test_close_failure_still_stops(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.close_outcome = CloseOutcome(CloseResult.FAILED, "musescore-web-instance-close exited with "
                                                                         "status 2")
        world.manager.request_stop(instance_id)
        world.wait_ended(instance_id)
        self.assertEqual(world.processes.of(instance_id)[1:], GRACEFUL)
        self.assertTrue(world.log.matching("closing MuseScore failed: musescore-web-instance-close exited"))

    def test_leftover_processes_reported(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.stragglers[instance_id] = Sweep(killed=[41, 42], survivors=[43])
        world.manager.request_stop(instance_id)
        world.wait_ended(instance_id)
        self.assertTrue(world.log.matching("warning: killed leftover processes: 41, 42"))
        self.assertTrue(world.log.matching("error: leftover processes survived SIGKILL: 43"))

    def test_end_routine_runs(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        (world.layout.user_app_data(instance_id) / "new_project.mscz").write_text("unsaved")
        world.manager.request_stop(instance_id)
        ended = world.wait_ended(instance_id)
        self.assertEqual(len(ended["rescued"]), 1)
        self.assertTrue(ended["rescued"][0].endswith(f"unsaved new score ({instance_id[:8]}).mscz"))
        self.assertIsNone(ended["kept_data_dir"])
        self.assertFalse(world.layout.runtime_dir(instance_id).exists())


class ContainerStop(unittest.TestCase):
    def test_every_instance_stopped_in_parallel(self) -> None:
        world = ManagerWorld(self)
        ids = [world.start() for _ in range(3)]
        world.processes.close_gate = threading.Event()
        answer: list[list[str]] = []
        stopper = threading.Thread(target=lambda: answer.append(world.manager.shutdown(40)))
        stopper.start()
        closes = lambda: [event for event in world.processes.events if event[0] == "close"]  # noqa: E731
        wait_until(lambda: len(closes()) == 3, "all three closes to run at once")
        # 40s leaves room for the whole stop timeout (15) after the SIGKILL wait (5), the end reserve (3)
        # and the close's own grace (2): the SIGTERM grace does not take from the close
        self.assertEqual({event[2] for event in closes()}, {15})
        world.processes.close_gate.set()
        stopper.join(10)
        self.assertEqual(answer, [[]])
        for instance_id in ids:
            self.assertEqual(world.manager.describe(instance_id)["reason"], "container-stopping")
        self.assertIsInstance(world.manager.request_instance(), ShuttingDown)

    def test_close_shortened_to_fit(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.close_gate = threading.Event()
        stopper = threading.Thread(target=lambda: world.manager.shutdown(20))
        stopper.start()
        closes = lambda: [event for event in world.processes.events if event[0] == "close"]  # noqa: E731
        wait_until(lambda: len(closes()) == 1, "the close")
        # 20s minus the SIGKILL wait (5), the end reserve (3) and the close's own grace (2)
        self.assertEqual(closes()[0][2], 10)
        self.assertTrue(world.log.matching("closing MuseScore with 10s instead of 15s to fit the container stop"))
        world.processes.close_gate.set()
        stopper.join(10)
        self.assertEqual(world.manager.describe(instance_id)["reason"], "container-stopping")

    def test_waiting_requests_are_answered(self) -> None:
        world = ManagerWorld(self)
        thread, result = world.request()
        wait_until(lambda: world.ids(), "the request")
        world.manager.shutdown(40)
        self.assertEqual(world.outcome(thread, result).reason, Reason.CONTAINER_STOPPING)

    def test_budget_bounds_the_wait(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.processes.sweep_gate = threading.Event()
        self.assertEqual(world.manager.shutdown(0.2), [instance_id])
        self.assertTrue(world.log.matching("no time left in the container stop to close MuseScore gracefully"))


class Readoption(unittest.TestCase):
    def adoptable(self, world: ManagerWorld, instance_id: str = ID) -> FakeLauncher:
        launcher = FakeLauncher(instance_id, 4321, 99, world.processes.events)
        world.processes.adoptable[(4321, 99)] = launcher
        return launcher

    def test_running_instance_keeps_its_timers(self) -> None:
        world = ManagerWorld(self)
        since = world.clock.now() - timedelta(minutes=25)
        world.write_state_record(ID, state="DETACHED", pages=0, state_since=iso_utc(since))
        self.adoptable(world)
        world.manager.recover()
        self.assertEqual(world.state(ID), "DETACHED")
        self.assertTrue(world.log.matching(f"[msw {ID[:8]}] re-adopted (DETACHED)"))
        world.poll(299)
        self.assertEqual(world.state(ID), "DETACHED")
        world.poll(1)
        self.assertEqual(world.wait_ended(ID)["reason"], "idle")

    def test_reused_pid_is_not_adopted(self) -> None:
        world = ManagerWorld(self)
        world.write_state_record(ID)  # pid 4321, start time 99: no such process now
        world.processes.adoptable[(4321, 100)] = FakeLauncher(ID, 4321, 100, world.processes.events)
        world.manager.recover()
        ended = world.manager.describe(ID)
        self.assertEqual((ended["state"], ended["reason"]), ("ENDED", "adoption-failed"))
        self.assertEqual(ended["description"], "It stopped working while MuseScore Web's session manager restarted: "
                                               "its launcher (pid 4321) is no longer running.")
        self.assertEqual(world.processes.of(ID), [("sweep",)], "the other process is never signalled")
        self.assertFalse(world.layout.runtime_dir(ID).exists())
        self.assertFalse(world.layout.state_dir(ID).exists())

    def test_unhealthy_instance_is_stopped(self) -> None:
        world = ManagerWorld(self)
        world.write_state_record(ID)
        self.adoptable(world)
        world.selkies.down.add(ID)
        world.manager.recover()
        ended = world.manager.describe(ID)
        self.assertIn("it does not answer (connection refused)", ended["description"])
        self.assertEqual(world.processes.of(ID), [("KILL",), ("sweep",), ("release",)])

    def test_unusable_state_records(self) -> None:
        cases = {
            "not json": "cannot be read",
            json.dumps({"version": 2}): "is invalid",
            None: "it has no state record",
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                world = ManagerWorld(self)
                world.write_state_record(ID)
                if content is None:
                    world.layout.state_record(ID).unlink()
                else:
                    world.layout.state_record(ID).write_text(content)
                world.manager.recover()
                self.assertIn(expected, world.manager.describe(ID)["description"])

    def test_state_record_validation(self) -> None:
        world = ManagerWorld(self)
        for fields in ({"pid": True}, {"pid": "4321"}, {"state": "ENDED"}, {"state": "STOPPING"},
                       {"reason": "idle"}, {"reason": "idle", "state": "STOPPING", "description": None},
                       {"state": "LOST"}, {"created_at": "yesterday"}, {"id": "f" * 32}, {"spare": 0}):
            with self.subTest(fields=fields):
                world.write_state_record(ID, **fields)
                with self.assertRaises(StateRecordError):
                    StateRecord.load(world.layout.state_record(ID), ID)

    def test_interrupted_start_is_ready(self) -> None:
        world = ManagerWorld(self)
        world.write_state_record(ID, state="STARTING", pages=0, last_attached_at=None)
        self.adoptable(world)
        world.manager.recover()
        self.assertEqual(world.state(ID), "READY")
        world.poll(119)
        self.assertEqual(world.state(ID), "READY")
        world.poll(1)
        self.assertEqual(world.wait_ended(ID)["reason"], "never-attached")

    def test_interrupted_stop_is_finished(self) -> None:
        world = ManagerWorld(self)
        world.write_state_record(ID, state="STOPPING", reason="user-closed",
                                 description="It was closed from the list of running MuseScores.")
        self.adoptable(world)
        world.manager.recover()
        ended = world.wait_ended(ID)
        self.assertEqual(ended["reason"], "user-closed")
        self.assertEqual(world.processes.of(ID), GRACEFUL)

    def test_leftover_data_is_ended(self) -> None:
        world = ManagerWorld(self)
        world.write_state_record(ID)
        world.layout.state_record(ID).unlink()
        world.layout.runtime_dir(ID).rename(world.root / "gone")  # the container restarted: /run is empty
        (world.layout.user_app_data(ID) / "new_project.mscz").write_text("unsaved")
        world.manager.recover()
        ended = world.manager.describe(ID)
        self.assertEqual((ended["reason"], ended["description"]),
                         ("server-restarted", "MuseScore Web was restarted since this MuseScore was opened."))
        self.assertEqual(len(ended["rescued"]), 1)
        self.assertEqual(world.processes.events, [])

    def test_unexpected_runtime_entries_left_alone(self) -> None:
        world = ManagerWorld(self)
        (world.layout.runtime_instances / "lost+found").mkdir()
        world.manager.recover()
        self.assertTrue((world.layout.runtime_instances / "lost+found").exists())
        self.assertTrue(world.log.matching("unexpected entry"))

    def test_recover_starts_the_spare(self) -> None:
        world = ManagerWorld(self, spare_instances=1)
        world.manager.recover()
        self.assertEqual([view["spare"] for view in world.manager.instances()], [True])


class Records(unittest.TestCase):
    def test_tombstones_are_forgotten_after_a_week(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        world.manager.request_stop(instance_id)
        world.wait_ended(instance_id)
        world.poll(TOMBSTONE_RETENTION_SECONDS)
        self.assertIsNotNone(world.manager.describe(instance_id))
        world.poll(1)
        self.assertIsNone(world.manager.describe(instance_id))

    def test_unwritable_state_record_is_reported(self) -> None:
        world = ManagerWorld(self)
        instance_id = world.start()
        record = world.layout.state_record(instance_id)
        record.unlink()
        record.mkdir()
        world.selkies.pages[instance_id] = 1
        world.poll()
        [problem] = world.manager.describe(instance_id)["problems"]
        self.assertTrue(problem.startswith("its state record cannot be written, so it would not survive a manager "
                                           "restart"))

    def test_internal_error_in_the_ticker_is_fatal(self) -> None:
        world = ManagerWorld(self)
        world.start()

        def broken(socket_path: object, which: str) -> int:
            raise RuntimeError("a bug")

        world.selkies.page_count = broken  # type: ignore[method-assign]
        world.clock.advance(5)
        stop = threading.Event()
        ticker = threading.Thread(target=world.manager.run_ticker, args=(stop, 0.01))
        ticker.start()
        wait_until(world.manager.fatal.is_set, "the fatal flag")
        stop.set()
        ticker.join(10)
        self.assertTrue(world.log.matching("internal error; the session manager exits and is restarted"))


if __name__ == "__main__":
    unittest.main()
