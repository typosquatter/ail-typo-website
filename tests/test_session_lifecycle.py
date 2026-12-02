"""Offline regression tests; no Redis server or DNS/HTTP requests required."""

import gc
import json
import threading
import unittest
import weakref
from argparse import Namespace
from unittest.mock import patch

import redis


class MemoryRedis:
    def __init__(self):
        self.values = {}

    def exists(self, key):
        return key in self.values

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = str(value).encode()

    def expire(self, key, seconds):
        return True


# Load the application with default settings, ignoring deployment configuration.
with patch("os.path.isfile", return_value=True), \
        patch("configparser.ConfigParser.read", return_value=[]), \
        patch.object(redis, "Redis", return_value=MemoryRedis()):
    from app import utils

from app import session as session_module


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.redis = MemoryRedis()
        self.addCleanup(patch.stopall)
        patch.object(session_module, "red", self.redis).start()
        patch.object(session_module, "check_warning_list", side_effect=lambda data, work: data).start()
        patch.object(session_module.ail_typo_squatting, "dnsResolving", side_effect=self.resolve).start()
        patch.object(session_module.Session, "get_website_info", return_value={}).start()
        self.release = threading.Event()
        self.workers = []
        utils.sessions.clear()

    def tearDown(self):
        self.release.set()
        for session in utils.sessions[:]:
            session.stop()
        for worker in self.workers:
            worker.join(5)
        utils.sessions.clear()

    @staticmethod
    def resolve(domains, *args, **kwargs):
        return {domains[0]: {"NotExist": False}}

    def make_session(self, count=2):
        session = session_module.Session("example.com", {}, {})
        session.thread_count = 2
        session.variations_list = [(f"example-{i}.com", "omission") for i in range(count)]
        session.result = [{"example.com": {"NotExist": False}}] + [{} for _ in range(count)]
        session.website = "original website text"
        utils.sessions.append(session)
        return session

    def start(self, session):
        def worker_thread(*args, **kwargs):
            worker = threading.Thread(*args, **kwargs)
            self.workers.append(worker)
            return worker

        with patch.object(session_module, "Thread", side_effect=worker_thread):
            session.scan()

    def wait_for_workers(self):
        for worker in self.workers:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.workers.clear()

    def test_completed_scan_is_released_without_status_polling(self):
        session = self.make_session()
        self.start(session)
        self.wait_for_workers()
        self.assertNotIn(session, utils.sessions)
        saved = json.loads(self.redis.get(session.id))
        self.assertEqual(len([r for r in saved["result_list"] if r]), 3)
        self.assertFalse(saved["stopped"])
        self.assertEqual(session.status()["remaining"], 0)
        self.assertEqual(session.website, "")

    def test_empty_scan_is_released_without_workers(self):
        session = self.make_session(count=0)
        self.start(session)
        self.wait_for_workers()
        self.assertNotIn(session, utils.sessions)
        self.assertEqual(session.status()["complete"], 0)

    def test_save_failure_does_not_retain_stopped_session(self):
        session = self.make_session()
        with patch.object(session, "saveInfo", side_effect=redis.ConnectionError("unavailable")):
            with self.assertLogs(session_module.logger, level="ERROR"):
                session.stop()
        self.assertNotIn(session, utils.sessions)

    def test_empty_queue_does_not_mean_inflight_work_is_finished(self):
        session = self.make_session(count=1)
        entered = threading.Event()

        def resolve(*args, **kwargs):
            entered.set()
            self.release.wait(5)
            return self.resolve(*args, **kwargs)

        with patch.object(session_module.ail_typo_squatting, "dnsResolving", side_effect=resolve):
            self.start(session)
            self.assertTrue(entered.wait(2))
            status = session.status()
            self.assertFalse(status["stopped"])
            self.assertEqual(status["remaining"], 1)
            self.assertEqual(status["complete"], 0)
            self.assertIn(session, utils.sessions)
            self.assertFalse(self.redis.exists(session.id))
            self.release.set()
            self.wait_for_workers()

    def test_stop_waits_for_inflight_result_before_saving(self):
        session = self.make_session(count=20)
        session.thread_count = 1
        entered = threading.Event()

        def resolve(*args, **kwargs):
            entered.set()
            self.release.wait(10)
            return self.resolve(*args, **kwargs)

        with patch.object(session_module.ail_typo_squatting, "dnsResolving", side_effect=resolve):
            self.start(session)
            self.assertTrue(entered.wait(2))
            session.stop()
            session.stop()
            self.assertIn(session, utils.sessions)
            self.assertFalse(self.redis.exists(session.id))
            self.assertEqual(session.jobs.qsize(), 0)
            self.release.set()
            self.wait_for_workers()
        self.assertNotIn(session, utils.sessions)
        saved = json.loads(self.redis.get(session.id))
        self.assertTrue(saved["stopped"])
        self.assertTrue(saved["result_list"][1])
        self.assertEqual(session.jobs.unfinished_tasks, 0)

    def test_repeated_scans_are_garbage_collectable(self):
        refs = []
        for _ in range(20):
            session = self.make_session(count=1)
            refs.append(weakref.ref(session))
            self.start(session)
            self.wait_for_workers()
            del session
        gc.collect()
        self.assertEqual(len(utils.sessions), 0)
        self.assertTrue(all(ref() is None for ref in refs))

    def test_cache_replaces_changed_results_and_preserves_other_domains(self):
        session = self.make_session(count=0)
        cache_key = f"{session.md5Url}:omission"
        old = {"old.com": {"NotExist": False}}
        self.redis.set(cache_key, json.dumps([old]))
        for version in range(20):
            latest = {"example-0.com": {"NotExist": False, "website_title": str(version)}}
            session.result_algo["omission"] = [latest]
            session.saveInfo()
        self.assertEqual(json.loads(self.redis.get(cache_key)), [old, latest])

    def test_partial_cached_scan_does_not_discard_unvisited_domains(self):
        session = self.make_session(count=0)
        cache_key = f"{session.md5Url}:omission"
        first = {"first.com": {"NotExist": False}}
        second = {"second.com": {"NotExist": True}}
        self.redis.set(cache_key, json.dumps([first, second]))
        session.result_algo["omission"] = [first]
        session.saveInfo()
        self.assertEqual(json.loads(self.redis.get(cache_key)), [first, second])

    def test_worker_start_failure_releases_session_and_queue(self):
        session = self.make_session()
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot start thread")):
            with self.assertRaises(RuntimeError):
                session.scan()
        self.assertNotIn(session, utils.sessions)
        self.assertEqual(session.jobs.unfinished_tasks, 0)

    def test_status_waits_for_results_to_be_saved(self):
        session = self.make_session(count=1)
        saving = threading.Event()
        save_info = session.saveInfo

        def delayed_save():
            saving.set()
            self.release.wait(5)
            save_info()

        with patch.object(session, "saveInfo", delayed_save):
            self.start(session)
            self.assertTrue(saving.wait(2))
            self.assertGreater(session.status()["remaining"], 0)
            self.assertFalse(self.redis.exists(session.id))
            self.release.set()
            self.wait_for_workers()
        self.assertEqual(session.status()["remaining"], 0)
        self.assertTrue(self.redis.exists(session.id))

    def test_concurrent_stop_calls_save_once(self):
        session = self.make_session(count=0)
        with patch.object(session, "saveInfo", wraps=session.saveInfo) as save:
            callers = [threading.Thread(target=session.stop) for _ in range(10)]
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join(5)
                self.assertFalse(caller.is_alive())
            save.assert_called_once()
        self.assertNotIn(session, utils.sessions)


class ScanAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the routes without starting the perpetual sweeper.
        with patch.object(utils, "arg_parse", return_value=Namespace(nocache=False)), \
                patch.object(threading.Thread, "start"):
            import Flask_server
        cls.server = Flask_server

    def setUp(self):
        utils.sessions.clear()
        self.redis = MemoryRedis()
        self.addCleanup(patch.stopall)
        patch.object(self.server, "SESSION_MAX", 1).start()
        patch.object(self.server, "red", self.redis).start()
        patch.object(session_module, "red", self.redis).start()

    def tearDown(self):
        for session in utils.sessions[:]:
            session.stop()
        utils.sessions.clear()

    def test_fast_scan_is_registered_before_it_finishes(self):
        def generate(session, data):
            self.assertIn(session, utils.sessions)
            session.result = [{"example.com": {"NotExist": False}}]

        with patch.object(session_module.Session, "callVariations", generate):
            session = self.server.start_scan("example.com", {}, {})
        self.assertNotIn(session, utils.sessions)
        self.assertTrue(self.redis.exists(session.id))

    def test_initialization_failure_releases_capacity(self):
        with patch.object(session_module.Session, "callVariations", side_effect=ValueError("bad input")):
            with self.assertRaises(ValueError):
                self.server.start_scan("example.com", {}, {})
        self.assertEqual(utils.sessions, [])

    def test_concurrent_requests_cannot_exceed_capacity(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def generate(session, data):
            entered.set()
            release.wait(5)

        def start_scan():
            try:
                self.server.start_scan("example.com", {}, {})
            except Exception as exc:
                errors.append(exc)

        with patch.object(session_module.Session, "callVariations", generate):
            caller = threading.Thread(target=start_scan)
            caller.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertIsNone(self.server.start_scan("another.com", {}, {}))
                self.assertEqual(len(utils.sessions), 1)
            finally:
                release.set()
                caller.join(5)
        self.assertFalse(caller.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(utils.sessions, [])

    def test_both_scan_routes_return_json_when_capacity_is_full(self):
        utils.sessions.append(session_module.Session("existing.com", {}, {}))
        client = self.server.app.test_client()
        # Use the bundled suffix list only, so validation performs no HTTP calls.
        extract = self.server.tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)
        with patch.object(self.server, "set_info"), \
                patch.object(self.server.tldextract, "extract", extract):
            responses = [
                client.post("/typo", data={"url": "example.com", "omission": ""}),
                client.get("/api/example.com?omission"),
            ]
        for response in responses:
            self.assertEqual(response.status_code, 503)
            self.assertIn("Too many active scans", response.json["message"])

    def test_stopping_worker_still_occupies_capacity(self):
        session = session_module.Session("example.com", {}, {})
        session._active_workers = 1
        utils.sessions.append(session)
        session.stop()
        self.assertIsNone(self.server.start_scan("another.com", {}, {}))
        session._active_workers = 0
        session._finalize()
        self.assertEqual(utils.sessions, [])

    def test_status_is_available_when_scan_finishes_during_lookup(self):
        session = session_module.Session("example.com", {}, {})
        session.result = [{"example.com": {"NotExist": False}}]
        utils.sessions.append(session)

        def finish_during_lookup(key):
            existed = self.redis.exists(key)
            session._finalize()
            return existed

        with patch.object(self.server, "red") as redis_lookup:
            redis_lookup.exists.side_effect = finish_during_lookup
            response = self.server.app.test_client().get(f"/status/{session.id}")
        self.assertEqual(response.status_code, 200)

    def test_sweeper_leaves_initialization_alone_and_cancels_stalled_workers(self):
        session = session_module.Session("example.com", {}, {})
        utils.sessions.append(session)
        session.last_progress = 0
        self.server.cleanup_sessions()
        self.assertFalse(session.stopped)
        session._scan_started = True
        session._active_workers = 1
        self.server.cleanup_sessions()
        self.assertTrue(session.stopped)
        self.assertIn(session, utils.sessions)
        session._active_workers = 0
        session._finalize()


if __name__ == "__main__":
    unittest.main()
