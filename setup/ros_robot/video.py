"""S1 TCP H264 -> ROS CompressedVideo, without decode, resize or re-encode."""
import socket
from array import array
import time
import av
import rclpy
from rclpy.node import Node
from rclpy.executors import ExternalShutdownException
from diagnostic_msgs.msg import DiagnosticArray, DiagnosticStatus, KeyValue
from foxglove_msgs.msg import CompressedVideo
from h264 import prepare


class Video(Node):
    def __init__(self):
        super().__init__('s1_video_passthrough')
        self.publisher = self.create_publisher(CompressedVideo, '/s1/camera/video', 4)
        self.diagnostics = self.create_publisher(DiagnosticArray, '/diagnostics', 5)
        self.frames = self.byte_count = self.published = 0
        self.last_frame = self.reported = 0.
        self.previous_frames = self.previous_bytes = 0
        self.state = 'Waiting for S1 video'

    def report(self):
        now = time.monotonic()
        if now-self.reported < 1:
            return
        interval = max(now-self.reported, 1.)
        live = now-self.last_frame < 2
        values = {'fps': round((self.frames-self.previous_frames)/interval, 2),
            'mbit_s': round((self.byte_count-self.previous_bytes)*8/interval/1e6, 3),
            'frames_in': self.frames, 'frames_published': self.published,
            'pixel_decode': False, 'reencode': False, 'timestamp': 'Pi receipt, not sensor exposure'}
        status = DiagnosticStatus(name='S1 camera / H264 passthrough', hardware_id='RoboMaster USB',
            level=DiagnosticStatus.OK if live else DiagnosticStatus.STALE, message=self.state,
            values=[KeyValue(key=key, value=str(value)) for key,value in values.items()])
        message = DiagnosticArray(status=[status])
        message.header.stamp = self.get_clock().now().to_msg()
        self.diagnostics.publish(message)
        self.reported, self.previous_frames, self.previous_bytes = now, self.frames, self.byte_count

    def receive(self):
        parser = av.CodecContext.create('h264', 'r')
        parameters, waiting_for_keyframe = {}, True
        with socket.create_connection(('192.168.42.2', 40921), timeout=2) as connection:
            connection.settimeout(1)
            last_access_unit = time.monotonic()
            while rclpy.ok():
                rclpy.spin_once(self, timeout_sec=0)
                self.report()
                try:
                    chunk = connection.recv(65536)
                except socket.timeout:
                    if time.monotonic()-last_access_unit > 3:
                        raise TimeoutError('No fresh video frames')
                    continue
                if not chunk:
                    raise ConnectionError('S1 closed video stream')
                self.byte_count += len(chunk)
                for packet in parser.parse(chunk):
                    data, keyframe = prepare(bytes(packet), parameters)
                    if data is None:
                        continue
                    self.frames += 1
                    self.last_frame = last_access_unit = time.monotonic()
                    self.state = 'Live H264; pixels decoded on viewer'
                    if self.publisher.get_subscription_count() == 0:
                        waiting_for_keyframe = True
                        continue
                    if waiting_for_keyframe and not keyframe:
                        continue
                    waiting_for_keyframe = False
                    message = CompressedVideo()
                    message.timestamp = self.get_clock().now().to_msg()
                    message.frame_id, message.format = 's1_camera_optical_frame', 'h264'
                    message.data = array('B', data)
                    self.publisher.publish(message)
                    self.published += 1
                if time.monotonic()-last_access_unit > 3:
                    raise TimeoutError('H264 parser received no access units')


def main():
    rclpy.init()
    node = Video()
    try:
        while rclpy.ok():
            try:
                node.receive()
            except (OSError, ValueError, av.FFmpegError) as error:
                node.state = str(error)
                node.report()
                node.get_logger().warning('Video reconnect: ' + str(error))
                until = time.monotonic()+1
                while rclpy.ok() and time.monotonic()<until:
                    rclpy.spin_once(node, timeout_sec=.1)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
