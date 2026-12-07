import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from transport import (
    Worker, _BRIDGE_CONFLICT, _GROUP_RESULT, _MDNS_TIMEOUT, _NAV_BRIDGE,
    _mdns_ipv4, _parse_status, _web_ready, restart_groups,
)


PROFILE = {
    "id": "field1",
    "hosts": ["stale-lease.local", "field-1.local"],
    "user": "rtk",
    "host_key_alias": "snow-pi",
    "known_hosts": r"C:\RTK fleet\known_hosts",
    "hostname": "snow-pi",
    "http_port": 18091,
    "nav_port": 18784,
    "manual_port": 18766,
}
STATUS = (
    "RTK-FLEET/1 snow-pi 1 1 1 nginx.service=active "
    "rtk-navigation-autostart.service=active rtk-teleop-bridge.service=active "
    "rtk-c1.service=not-found"
)


class FakeSsh:
    def __init__(self, line, returncode=None):
        self.line = line
        self.returncode = returncode
        self.released = threading.Event()
        self.stdout = self

    def __iter__(self):
        yield from [self.line] if isinstance(self.line, str) else self.line
        if self.returncode is None:
            self.released.wait(10)

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.released.set()

    def wait(self):
        return self.returncode

    def close(self):
        pass


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.worker = Worker(PROFILE)
        self.addCleanup(self.worker.close)
        resolver = patch("transport._mdns_ipv4", return_value=())
        self.resolve = resolver.start()
        self.addCleanup(resolver.stop)
        http = patch.object(self.worker, "_start_http_tunnel", side_effect=lambda *_: FakeSsh(""))
        self.start_http = http.start()
        self.addCleanup(http.stop)

    def await_state(self, condition):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            state = self.worker.snapshot()
            if condition(state):
                return state
            time.sleep(0.01)
        self.fail(self.worker.snapshot())

    def test_strict_distinct_host_alias_and_loopback_forwards(self):
        argv = self.worker._ssh(PROFILE["hosts"][1], operator=True)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("HostKeyAlias=snow-pi", argv)
        self.assertIn('UserKnownHostsFile="C:/RTK fleet/known_hosts"', argv)
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertNotIn("127.0.0.1:18091:127.0.0.1:8080", argv)
        self.assertIn("127.0.0.1:18784:127.0.0.1:8784", argv)
        self.assertIn("127.0.0.1:18766:127.0.0.1:8766", argv)
        self.assertNotIn("-L", self.worker._ssh(PROFILE["hosts"][1]))
        web = self.worker._ssh(PROFILE["hosts"][1], http=True)
        self.assertIn("StrictHostKeyChecking=yes", web)
        self.assertIn("HostKeyAlias=snow-pi", web)
        self.assertIn("ExitOnForwardFailure=yes", web)
        self.assertIn("127.0.0.1:18091:127.0.0.1:8080", web)
        self.assertEqual(web.count("-L"), 1)
        self.assertIn("-N", web)

    def test_control_port_has_its_own_pinned_ssh_session(self):
        profile = {**PROFILE, "control_port": 18114}
        endpoint = PROFILE["hosts"][1]
        ctl = self.worker._ssh(endpoint, control=True, profile=profile)
        self.assertIn("StrictHostKeyChecking=yes", ctl)
        self.assertIn("HostKeyAlias=snow-pi", ctl)
        self.assertIn('UserKnownHostsFile="C:/RTK fleet/known_hosts"', ctl)
        self.assertIn("ExitOnForwardFailure=yes", ctl)
        self.assertIn("-N", ctl)
        self.assertEqual(ctl.count("-L"), 1)
        forward = "127.0.0.1:18114:127.0.0.1:8784"
        self.assertIn(forward, ctl)
        self.assertNotIn(forward, self.worker._ssh(endpoint, operator=True, profile=profile))
        self.assertNotIn(forward, self.worker._ssh(endpoint, http=True, profile=profile))

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_dedicated_control_recovers_without_restarting_data_paths(self, _probe, popen):
        self.worker.profile["control_port"] = 18114
        operator = FakeSsh([STATUS, STATUS])
        control = FakeSsh("")
        popen.side_effect = [operator, FakeSsh("", 255), control]
        self.worker.start()
        self.assertTrue(self.await_state(lambda state: state["web"] and popen.call_count == 3)["online"])
        self.assertEqual(self.start_http.call_count, 1)
        self.assertIsNone(operator.poll())
        self.worker.close()
        self.assertIsNotNone(control.poll())

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_failed_http_tunnel_reopens_without_replacing_operator_connection(self, probe, popen):
        operator = FakeSsh([STATUS, STATUS])
        http = FakeSsh("")
        popen.return_value = operator
        self.start_http.side_effect = [FakeSsh("", 255), http]
        self.worker.start()
        self.assertTrue(self.await_state(lambda state: state["web"])["online"])
        self.assertEqual(self.start_http.call_count, 2)
        probe.assert_called_once_with(PROFILE["http_port"])
        popen.assert_called_once()
        self.assertIsNone(operator.poll())
        self.worker.close()
        self.assertIsNotNone(http.poll())

    @patch("transport.sys.platform", "win32")
    @patch("transport.subprocess.run")
    def test_windows_mdns_resolves_only_configured_local_names_with_a_deadline(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "192.0.2.75 192.0.2.75 192.0.2.76\n", "")
        self.assertEqual(_mdns_ipv4("ubuntu.local"), ("192.0.2.75", "192.0.2.76"))
        self.assertEqual(run.call_args.args[0][-1], "ubuntu.local")
        self.assertEqual(run.call_args.kwargs["timeout"], _MDNS_TIMEOUT)
        self.assertEqual(_mdns_ipv4("192.0.2.123"), ())
        run.assert_called_once()
        run.side_effect = subprocess.TimeoutExpired("resolver", _MDNS_TIMEOUT)
        self.assertEqual(_mdns_ipv4("ubuntu.local"), ())

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_resolved_endpoint_keeps_the_same_pinned_key_and_hostname(self, _probe, popen):
        endpoint = "192.0.2.75"
        self.resolve.return_value = (endpoint,)
        popen.return_value = FakeSsh(STATUS)
        self.worker.start()
        self.assertEqual(self.await_state(lambda state: state["online"])["endpoint"], endpoint)
        command = popen.call_args.args[0]
        self.assertIn("HostKeyAlias=snow-pi", command)
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertEqual(command[-2], endpoint)
        self.assertIn('[ "$(hostname)" = snow-pi ]', command[-1])
        self.resolve.assert_called_once_with(PROFILE["hosts"][0])

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_unavailable_mdns_falls_back_to_configured_hosts(self, _probe, popen):
        popen.side_effect = [FakeSsh("Address unavailable", 255), FakeSsh(STATUS)]
        self.worker.start()
        self.assertEqual(self.await_state(lambda state: state["online"])["endpoint"], PROFILE["hosts"][1])
        self.assertEqual([entry.args[0][-2] for entry in popen.call_args_list], PROFILE["hosts"])

    @patch("transport.subprocess.run")
    def test_poweroff_uses_only_the_pinned_endpoint_and_never_retries(self, run):
        self.assertFalse(self.worker.poweroff()[0])
        run.assert_not_called()
        endpoint = PROFILE["hosts"][1]
        self.worker._publish({"online": True, "endpoint": endpoint})
        run.return_value = Mock(returncode=255)
        self.assertFalse(self.worker.poweroff()[0])
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[-2], endpoint)
        self.assertIn("HostKeyAlias=snow-pi", command)
        self.assertTrue(command[-1].endswith("exec sudo -n /usr/bin/systemctl poweroff --no-block"))

    def test_status_reports_robot_time_and_clock_drift(self):
        with patch("transport.time.time", return_value=1800000000):
            current = _parse_status(STATUS + " unix=1800000001", "snow-pi")[-1]
            stale = _parse_status(STATUS + " unix=946684800", "snow-pi")[-1]
        self.assertEqual((current["clock"], current["robot_time"]), ("ready", 1800000001))
        self.assertEqual(stale["clock"], "failed")

    def test_parse_status_validates_identity_and_flags(self):
        self.assertIsNone(_parse_status(STATUS, "rtk-hotel"))
        self.assertIsNone(_parse_status(STATUS.replace("1 1 1", "1 2 1"), "snow-pi"))
        web, navigation, manual, units, hardware = _parse_status(STATUS, "snow-pi")
        self.assertTrue(web and navigation and manual)
        self.assertEqual(units["nginx.service"], "active")
        self.assertEqual(units["rtk-c1.service"], "not-found")
        self.assertEqual(units["rtk-bridge.service"], "unknown")
        self.assertEqual(hardware, {"dji_usb": "unknown", "clock": "unknown", "driver": "unknown"})

    def test_clock_gate_and_usb_are_independent_of_driver_unit(self):
        for gate, clock in (
            ("active", "ready"), ("activating", "waiting"), ("failed", "failed"),
            ("inactive", "unknown"), ("not-found", "unknown"),
        ):
            with self.subTest(gate=gate):
                status = f"{STATUS} dji_usb=serial chrony-wait.service={gate} rtk-s1-driver.service=active"
                *_, hardware = _parse_status(status, "snow-pi")
                self.assertEqual(hardware, {"dji_usb": "serial", "clock": clock, "driver": "active"})

        *_, hardware = _parse_status(f"{STATUS} dji_usb=invalid", "snow-pi")
        self.assertEqual(hardware["dji_usb"], "unknown")
        self.assertEqual(self.worker.snapshot()["hardware"],
                         {"dji_usb": "unknown", "clock": "unknown", "driver": "unknown"})

    @patch("transport.HTTPConnection")
    def test_http_probe_is_passive_and_requires_html(self, connection):
        client = connection.return_value
        html = Mock(status=200)
        html.getheader.return_value = "text/html; charset=utf-8"
        clock = Mock(status=200)
        clock.read.return_value = b'{"unix": 1796069261.5}'
        client.getresponse.side_effect = [html, clock]
        self.assertTrue(_web_ready(PROFILE["http_port"]))
        self.assertEqual(client.request.call_args_list, [
            call("HEAD", "/index.html"), call("GET", "/robot-time"),
        ])
        clock.read.return_value = b'{"unix": "not-a-clock"}'
        client.getresponse.side_effect = [html, clock]
        self.assertFalse(_web_ready(PROFILE["http_port"]))

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_port_conflict_does_not_create_online_and_next_endpoint_recovers(self, probe, popen):
        conflict = FakeSsh("bind [127.0.0.1]:18091: Address already in use", 255)
        healthy = FakeSsh(STATUS + " dji_usb=rndis chrony-wait.service=failed rtk-s1-driver.service=inactive")
        popen.side_effect = [conflict, healthy]
        self.worker.start()
        state = self.await_state(lambda state: state["web"])
        self.assertEqual(state["endpoint"], "field-1.local")
        self.assertTrue(state["online"] and state["navigation"] and state["manual"])
        self.assertEqual(state["hardware"], {"dji_usb": "rndis", "clock": "failed", "driver": "inactive"})
        self.assertEqual(popen.call_count, 2)
        probe.assert_called_once_with(PROFILE["http_port"])
        self.worker.close()
        self.assertIsNotNone(healthy.poll())

    @patch("transport._RECONNECT_DELAY", 0.01)
    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_distinct_session_reconnects_after_disconnect(self, probe, popen):
        self.worker.profile["hosts"] = [PROFILE["hosts"][1]]
        first = FakeSsh(STATUS)
        second = FakeSsh(STATUS.replace("nginx.service=active", "nginx.service=failed"))
        popen.side_effect = [first, second]
        self.worker.start()
        self.await_state(lambda state: state["web"])
        first.kill()
        found = self.await_state(lambda state: state["services"]["nginx.service"] == "failed")
        self.assertTrue(found["online"])
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(probe.call_count, 2)
        self.worker.close()

    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_static_navigation_without_loader_or_bridge_is_unavailable(self, _probe, popen):
        popen.return_value = FakeSsh(STATUS.replace("autostart.service=active", "autostart.service=inactive"))
        self.worker.start()
        state = self.await_state(lambda state: state["online"])
        self.assertTrue(state["web"])
        self.assertFalse(state["navigation"])
        self.assertTrue(state["manual"])
        self.assertEqual(state["services"][_NAV_BRIDGE], "unknown")
        self.worker.close()

    @patch("transport._RECONNECT_DELAY", 30)
    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_new_hosts_wake_an_unconfigured_worker(self, _probe, popen):
        self.worker.profile["hosts"] = []
        waiting = threading.Event()
        original_wait = self.worker._profile_changed.wait

        def observe_wait(timeout):
            waiting.set()
            return original_wait(timeout)

        popen.return_value = FakeSsh(STATUS)
        with patch.object(self.worker._profile_changed, "wait", side_effect=observe_wait):
            self.worker.start()
            try:
                self.assertTrue(waiting.wait(2))
                popen.assert_not_called()
                settings = {"hostname": PROFILE["hostname"], "user": PROFILE["user"],
                            "hosts": ["new.field.local"]}
                self.assertTrue(self.worker.update_connection(settings, Mock()))
                self.assertEqual(self.await_state(lambda s: s["online"])["endpoint"], "new.field.local")
                self.assertEqual(popen.call_count, 1)
            finally:
                self.worker.close()

    @patch("transport._RECONNECT_DELAY", 30)
    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready", return_value=True)
    def test_live_endpoint_stays_active_until_disconnect_then_uses_new_hosts(self, _probe, popen):
        first = FakeSsh(STATUS)
        second = FakeSsh(STATUS)
        popen.side_effect = [first, second]
        self.worker.start()
        try:
            old_endpoint = self.await_state(lambda state: state["online"])["endpoint"]
            self.assertEqual(old_endpoint, PROFILE["hosts"][0])
            save = Mock()
            settings = {"hostname": PROFILE["hostname"], "user": PROFILE["user"],
                        "hosts": ["new.field.local"]}
            self.assertFalse(self.worker.update_connection({**settings, "hostname": "other-pi"}, save))
            save.assert_not_called()
            self.assertTrue(self.worker.update_connection(settings, save))
            save.assert_called_once()
            self.assertIsNone(first.poll())
            self.assertEqual(popen.call_count, 1)
            self.assertEqual(self.worker.snapshot()["endpoint"], old_endpoint)
            first.kill()
            self.await_state(lambda state: state["endpoint"] == "new.field.local")
            self.assertEqual(popen.call_count, 2)
            self.assertEqual(popen.call_args.args[0][-2], "new.field.local")
        finally:
            self.worker.close()

    @patch("transport._RECONNECT_DELAY", 30)
    @patch("transport.subprocess.Popen")
    @patch("transport._web_ready")
    def test_pending_old_identity_cannot_publish_after_offline_edit(self, probe, popen):
        old_probe_pending = threading.Event()
        release_probe = threading.Event()
        first = FakeSsh(STATUS)
        second = FakeSsh(STATUS.replace("snow-pi", "replacement"))
        connection_commands = []

        def open_ssh(command, **_kwargs):
            connection_commands.append(command)
            if len(connection_commands) == 1:
                return first
            self.assertIsNotNone(first.poll())
            self.assertFalse(self.worker.snapshot()["online"])
            return second

        def read_web(_port):
            if len(connection_commands) == 1:
                old_probe_pending.set()
                if not release_probe.wait(3):
                    raise TimeoutError("Test did not release the old probe")
            return True

        popen.side_effect = open_ssh
        probe.side_effect = read_web
        self.worker.start()
        try:
            self.assertTrue(old_probe_pending.wait(2))
            self.assertFalse(self.worker.snapshot()["online"])
            save = Mock()
            self.assertTrue(self.worker.update_connection({
                "hostname": "replacement", "user": "operator", "hosts": ["replacement.local"],
            }, save))
            self.assertFalse(self.worker.snapshot()["online"])
            release_probe.set()
            self.assertEqual(self.await_state(lambda s: s["online"])["endpoint"], "replacement.local")
            self.assertEqual(len(connection_commands), 2)
            new = connection_commands[1]
            self.assertEqual(new[new.index("-l") + 1], "operator")
            self.assertIn('[ "$(hostname)" = replacement ]', new[-1])
            self.assertIn("HostKeyAlias=snow-pi", new)
        finally:
            release_probe.set()
            self.worker.close()

    @patch("transport.subprocess.run")
    def test_restart_fails_closed_and_does_not_retry_timeout(self, run):
        self.assertFalse(self.worker.restart("nginx.service")[0])
        self.assertFalse(self.worker.restart("nginx.service; other-command")[0])
        run.assert_not_called()
        process = Mock()
        process.poll.return_value = None
        state = self.worker.snapshot()
        state.update(online=True, endpoint=PROFILE["hosts"][1])
        state["services"]["rtk-c1.service"] = "not-found"
        state["services"]["nginx.service"] = "active"
        self.worker._publish(state, process)
        self.assertFalse(self.worker.restart("rtk-c1.service")[0])
        run.assert_not_called()

        run.side_effect = subprocess.TimeoutExpired("ssh", 35)
        ok, message = self.worker.restart("nginx.service")
        self.assertFalse(ok)
        self.assertIn("неизвестен", message)
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[-2], PROFILE["hosts"][1])
        self.assertIn('[ "$(hostname)" = snow-pi ]', argv[-1])
        self.assertTrue(argv[-1].endswith("exec sudo -n /usr/bin/systemctl restart nginx.service"))

    @patch("transport.subprocess.run")
    def test_restart_returns_systemd_result_and_rejects_parallel_request(self, run):
        process = Mock()
        process.poll.return_value = None
        state = self.worker.snapshot()
        state.update(online=True, endpoint=PROFILE["hosts"][1])
        state["services"]["nginx.service"] = "active"
        self.worker._publish(state, process)

        def successful_restart(*args, **kwargs):
            self.assertFalse(self.worker.restart("nginx.service")[0])
            return subprocess.CompletedProcess(args[0], 0, "", "")

        run.side_effect = successful_restart
        self.assertTrue(self.worker.restart("nginx.service")[0])
        run.assert_called_once()

    @patch("transport.subprocess.run")
    def test_bridge_conflict_returns_without_stopping_other_bridge(self, run):
        process = Mock()
        process.poll.return_value = None
        state = self.worker.snapshot()
        state.update(online=True, endpoint=PROFILE["hosts"][1])
        state["services"]["rtk-teleop-bridge.service"] = "inactive"
        self.worker._publish(state, process)
        run.return_value = subprocess.CompletedProcess([], 24, f"{_BRIDGE_CONFLICT} {_NAV_BRIDGE}", "")
        ok, message = self.worker.restart("rtk-teleop-bridge.service")
        self.assertFalse(ok)
        self.assertIn("Мост навигации", message)
        run.assert_called_once()
        command = run.call_args.args[0][-1]
        self.assertIn(f"for conflict in {_NAV_BRIDGE} rtk-nav2-bridge.service", command)
        self.assertLess(command.index("exit 24"), command.index("exec sudo"))

    def test_group_scope_uses_only_active_or_failed_services_and_current_bridge(self):
        services = {
            "nginx.service": "active",
            "rtk-navigation-autostart.service": "inactive",
            _NAV_BRIDGE: "failed",
            "rtk-teleop-bridge.service": "active",
            "rtk-s1-driver.service": "active",
            "rtk-s1-telemetry.service": "failed",
            "rtk-s1-video.service": "active",
            "rtk-camera-controls.service": "not-found",
            "rtk-c1.service": "inactive",
            "rtk-c1-relay.service": "activating",
        }
        groups = restart_groups({"online": True, "services": services})
        self.assertEqual(groups["dji"]["units"], ["rtk-s1-driver.service", "rtk-s1-telemetry.service",
                                                 "rtk-s1-video.service"])
        self.assertEqual(groups["dji"]["state"], "failed")
        self.assertEqual(groups["web"]["units"], ["nginx.service", "rtk-teleop-bridge.service"])
        self.assertEqual(groups["lidar"]["units"], [])
        self.assertEqual(restart_groups({"online": False, "services": services})["dji"]["units"], [])
        services.update({"rtk-teleop-bridge.service": "inactive",
                         "rtk-navigation-autostart.service": "active",
                         "rtk-nav2-bridge.service": "active"})
        self.assertEqual(restart_groups({"online": True, "services": services})["web"]["units"],
                         ["nginx.service", "rtk-navigation-autostart.service"])

    @patch("transport.subprocess.run")
    def test_group_pins_one_ssh_session_reports_partial_result_and_does_not_retry(self, run):
        state = self.worker.snapshot()
        state.update(online=True, endpoint=PROFILE["hosts"][1])
        driver, telemetry, video = "rtk-s1-driver.service", "rtk-s1-telemetry.service", "rtk-s1-video.service"
        state["services"].update({driver: "active", telemetry: "failed", video: "active"})
        self.worker._publish(state)
        self.assertFalse(self.worker.restart_group("dji", [driver])[0])
        run.assert_not_called()
        run.return_value = subprocess.CompletedProcess([], 0, "\n".join((
            f"{_GROUP_RESULT} {driver} ok",
            f"{_GROUP_RESULT} {telemetry} failed",
            f"{_GROUP_RESULT} {video} ok",
        )), "")
        ok, message = self.worker.restart_group("dji", [driver, telemetry, video])
        self.assertFalse(ok)
        self.assertIn("Драйвер DJI, Видео DJI", message)
        self.assertIn("Ошибка перезапуска — Телеметрия DJI", message)
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[-2], PROFILE["hosts"][1])
        command = argv[-1]
        self.assertLess(command.index('$(hostname)'), command.index('sudo -n /usr/bin/systemctl'))
        self.assertIn("PartOf", command)
        self.assertIn("rtk-stand.service", command)
        self.assertIn('active|failed', command)
        self.assertLess(command.index(f"unit={driver}"), command.index(f"unit={video}"))

    @patch("transport.subprocess.run")
    def test_group_reports_received_confirmation_when_ssh_times_out(self, run):
        state = self.worker.snapshot()
        state.update(online=True, endpoint=PROFILE["hosts"][1])
        lidar, relay = "rtk-c1.service", "rtk-c1-relay.service"
        state["services"].update({lidar: "active", relay: "active"})
        self.worker._publish(state)
        run.side_effect = subprocess.TimeoutExpired("ssh", 75, output=f"{_GROUP_RESULT} {lidar} ok\n".encode())
        ok, message = self.worker.restart_group("lidar")
        self.assertFalse(ok)
        self.assertIn("Перезапущены — Лидар C1", message)
        self.assertIn("Не получено подтверждение — Ретранслятор лидара", message)
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
