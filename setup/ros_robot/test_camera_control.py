"""Inert recording tests and synthetic snapshot checks; no SDK or motor commands."""
import tempfile,time,unittest
import threading
from pathlib import Path
from unittest.mock import Mock,patch
import av
from camera_control import CameraFiles

class CameraTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.camera=CameraFiles(Path(self.temp.name)/'raw',Path(self.temp.name)/'published')
        self.addCleanup(self.camera.close)

    def packet(self):
        from fractions import Fraction
        codec=av.CodecContext.create('libx264','w');codec.width=128;codec.height=96
        codec.pix_fmt='yuv420p';codec.time_base=Fraction(1,30)
        codec.options={'preset':'ultrafast','tune':'zerolatency','x264-params':'repeat-headers=1:bframes=0'}
        frame=av.VideoFrame(128,96,'yuv420p')
        for p in frame.planes:p.update(bytes([128])*p.buffer_size)
        return b''.join(bytes(p) for p in codec.encode(frame))

    def test_snapshot_decodes_synthetic_keyframe_and_publishes_jpeg(self):
        now=time.time_ns();self.camera.receive(self.packet(),now,now)
        self.camera.snapshot();self.camera.snapshot_worker.join(3)
        self.assertFalse(self.camera.snapshot_busy)
        self.assertTrue(self.camera.last_snapshot.endswith('.jpg'),self.camera.error)
        self.assertTrue((self.camera.published/Path(self.camera.last_snapshot).name).is_file())

    def test_stale_input_and_bounded_gop(self):
        now=time.time_ns();packet=self.packet()
        self.camera.receive(packet,now-10**9,now);self.assertFalse(self.camera.fresh())
        with self.assertRaises(RuntimeError):self.camera.snapshot()
        self.camera.receive(packet,now,now)
        self.camera.arrival-=1
        with self.assertRaises(RuntimeError):self.camera.start()
        for _ in range(100):
            self.camera.receive(b'\0\0\1\x41\x9a',now,now)
        self.assertLessEqual(len(self.camera.frames),90)
        self.assertLessEqual(self.camera.frame_bytes,4*1024*1024)

    def test_end_to_end_freshness_and_gop_integrity(self):
        from fractions import Fraction
        codec=av.CodecContext.create('libx264','w');codec.width=128;codec.height=96
        codec.pix_fmt='yuv420p';codec.time_base=Fraction(1,30)
        codec.options={'preset':'ultrafast','tune':'zerolatency','x264-params':'repeat-headers=1:bframes=0:scenecut=0'}
        packets=[]
        for i in range(4):
            frame=av.VideoFrame(128,96,'yuv420p')
            for plane in frame.planes:plane.update(bytes([80+i])*plane.buffer_size)
            packets.extend(bytes(p) for p in codec.encode(frame))
        t=1_000_000_000
        with patch('camera_control.time.monotonic',return_value=10):
            self.camera.receive(packets[0],t-490_000_000,t)
        with patch('camera_control.time.monotonic',return_value=10.49):
            self.assertFalse(self.camera.fresh())
        for seq_available in (False,True):
            self.camera.invalidate()
            for n in (0,1,3):
                stamp=t+n*33_000_000
                self.camera.receive(packets[n],stamp,stamp,b'camera',n+1 if seq_available else None)
                if n<2:self.assertEqual(len(self.camera.frames),n+1)
            self.assertFalse(self.camera.fresh(),'a missing P-frame breaks this GOP')
        self.camera.receive(packets[0],t,t,b'camera',1)
        self.camera.receive(packets[1],t+33_000_000,t+33_000_000,b'new camera',2)
        self.assertFalse(self.camera.fresh())

    def test_status_cannot_reopen_recorder_while_previous_worker_finishes(self):
        started,release=threading.Event(),threading.Event()
        self.addCleanup(release.set)
        process=Mock();process.poll.return_value=0
        def wait():
            started.set();release.wait(3);return 1
        process.wait.side_effect=wait
        now=time.time_ns();self.camera.receive(self.packet(),now,now)
        with patch('camera_control.subprocess.Popen',return_value=process) as spawn:
            self.camera.start();self.assertTrue(started.wait(2))
            self.assertEqual(self.camera.status()['state'],'recording')
            try:
                with self.assertRaises(RuntimeError):self.camera.start()
                self.assertEqual(spawn.call_count,1)
            finally:release.set()
            self.camera.worker.join(2)
            self.assertEqual(self.camera.status()['state'],'error')

    def test_record_controls_start_one_passive_recorder_and_signal_stop(self):
        now=time.time_ns();self.camera.receive(self.packet(),now,now)
        process=Mock();process.poll.return_value=None
        with patch('camera_control.subprocess.Popen',return_value=process) as spawn,patch('camera_control.threading.Thread'):
            self.assertEqual(self.camera.start()['state'],'recording')
            self.assertIn('record_odometry.py',spawn.call_args.args[0][1])
            self.assertIn('--camera',spawn.call_args.args[0])
            with self.assertRaises(RuntimeError):self.camera.start()
            self.assertEqual(self.camera.stop()['state'],'processing')
            process.send_signal.assert_called_once()
            self.camera.recorder=None

if __name__=='__main__':unittest.main()
