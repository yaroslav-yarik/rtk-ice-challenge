from http.client import HTTPConnection
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from snow_desk import BOARD, LOCAL_PORTS, PREFIX, create_snow_desk


class TestSnowDesk(TestCase):
    def test_snow_serves_from_its_own_worker_and_tunnels(self):
        class FakeWorker:
            def __init__(self, profile):
                self.profile = profile

            def start(self):
                pass

            def close(self):
                pass

            def snapshot(self):
                return {"online": True, "web": True, "navigation": True, "services": {}}

        with create_snow_desk({"id": BOARD, "hostname": "snow-pi", "user": "rtk"}, 0, FakeWorker) as server:
            self.assertEqual(list(server.workers), [BOARD])
            self.assertEqual(server.workers[BOARD].profile["nav_port"], LOCAL_PORTS["nav_port"])
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def request(path):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    connection.request("GET", path)
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            try:
                self.assertEqual(request("/")[0], 302)
                self.assertEqual(request("/competition/rdk-x5/city/")[0], 404)
                self.assertIn(b'"online": true', request(PREFIX + "state")[1])
                with patch("competition.site.upstream", return_value=(200, b'{"state":"idle","message":"ready"}')) as upstream:
                    self.assertEqual(request(PREFIX + "pi-route/status")[0], 200)
                    self.assertEqual(upstream.call_args.args[0], LOCAL_PORTS["route_port"])
                    self.assertEqual(request(PREFIX + "robot-media/status")[0], 200)
                    self.assertEqual(upstream.call_args.args[0], LOCAL_PORTS["media_port"])
            finally:
                server.shutdown()
                worker.join()
