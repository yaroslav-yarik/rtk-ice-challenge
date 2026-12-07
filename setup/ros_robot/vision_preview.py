"""Passive ROS43 camera -> YOLO preview. No SDK, services or movement publishers."""
import argparse
import json
from pathlib import Path
import sys
import threading
import time
import cv2
import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import CompressedImage
from foxglove_msgs.msg import CompressedVideo
from std_msgs.msg import String
from h264_input import H264Input
from yolo_obb import Detector, annotate
from object_consensus import ObjectConsensus


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model')
    parser.add_argument('--readers-dir', type=Path)
    parser.add_argument('--letter-model', type=Path)
    parser.add_argument('--snow-animal-model', type=Path)
    args = parser.parse_args()
    if bool(args.readers_dir) != bool(args.letter_model):
        parser.error('--readers-dir and --letter-model must be supplied together')
    readers = None
    snow = None
    model = Detector(args.model)
    if args.snow_animal_model and not args.readers_dir:
        parser.error('--snow-animal-model requires --readers-dir and --letter-model')
    if args.readers_dir:
        sys.path.insert(0, str(args.readers_dir.resolve()))
        if args.snow_animal_model:
            from snow_preview import SnowReaders, annotate_snow
            snow = SnowReaders(model.names, args.letter_model, args.snow_animal_model)
        else:
            from region_preview import Readers, annotate_readings
            readers = Readers(args.letter_model)
    cv2.setNumThreads(1)
    rclpy.init(domain_id=43)
    node = Node('rtk_vision_preview', start_parameter_services=False)
    video = H264Input(stale_ms=1000, shared_source_clock=True)
    preview = node.create_publisher(CompressedImage, '/vision/preview/compressed', 1)
    status = node.create_publisher(String, '/vision/status', 1)
    camera = node.create_publisher(CompressedImage, '/s1/camera/preview', 1)
    stop = threading.Event()
    errors = []
    now_ros = lambda: node.get_clock().now().nanoseconds

    def receive(message, info):
        gid = info.get('publisher_gid', {}) if isinstance(info, dict) else info.publisher_gid
        if isinstance(gid, dict):
            gid = gid.get('data', [])
        try:
            identity = bytes(gid).hex()
        except (TypeError, ValueError):
            identity = ''
        video.push(message.data, message.timestamp.sec * 10**9 + message.timestamp.nanosec,
                   time.monotonic_ns(), now_ros(), format=message.format, frame_id=message.frame_id,
                   publisher=identity, publisher_count=node.count_publishers('/s1/camera/video'))

    node.create_subscription(CompressedVideo, '/s1/camera/video', receive,
                             QoSProfile(depth=4, reliability=ReliabilityPolicy.RELIABLE))

    def publish(image, stamp, publisher=preview, quality=80):
        ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            raise RuntimeError('Preview JPEG encoding failed')
        message = CompressedImage()
        message.header.stamp.sec, message.header.stamp.nanosec = divmod(stamp, 10**9)
        message.header.frame_id = 's1_camera_optical_frame'
        message.format = 'jpeg'
        message.data = encoded.tobytes()
        publisher.publish(message)

    def decode():
        next_preview, last_preview = 0, None
        try:
            while not stop.is_set():
                if not video.decode_next():
                    stop.wait(.003)
                    continue
                now = time.monotonic_ns()
                if now < next_preview or not camera.get_subscription_count():
                    continue
                next_preview = now + 125_000_000
                frame, _ = video.latest(now, now_ros())
                if frame is None or frame.provenance['seq'] == last_preview:
                    continue
                last_preview = frame.provenance['seq']
                height, width = frame.image.shape[:2]
                image = (cv2.resize(frame.image, (640, round(height * 640 / width)), interpolation=cv2.INTER_AREA)
                         if width > 640 else frame.image)
                publish(image, frame.provenance['source_stamp_ns'], camera, 65)
        except Exception as error:
            errors.append(type(error).__name__)
            video.invalidate('decoder_failed')

    def process():
        last_seq, processed = -1, 0
        consensus = ObjectConsensus()
        try:
            while not stop.is_set():
                started = time.monotonic()
                frame, reason = video.latest(time.monotonic_ns(), now_ros())
                report = dict(state='WAITING', reason=reason, frames=processed, names=model.names,
                              task=model.task, input_size=model.size)
                if snow is not None:
                    report['profile'] = 'snow'
                if frame is not None and frame.provenance['seq'] != last_seq and not errors:
                    last_seq = frame.provenance['seq']
                    rejected = []
                    found = model.predict_snow(frame.image) if snow else model.predict(frame.image, rejected=rejected)
                    snow_objects = snow.predict(frame.image, found) if snow else None
                    regions = readers.predict(frame.image, found) if readers else None
                    aggregation_started = time.monotonic()
                    proposed = consensus.preview_at(regions, time.monotonic(), frame.provenance) if not snow else consensus
                    report['aggregation_ms'] = round((time.monotonic()-aggregation_started)*1000, 3)
                    elapsed = (time.monotonic() - started) * 1000
                    report['inference_ms'] = round(elapsed, 1)
                    canvas = (annotate_snow(frame.image, snow_objects, elapsed) if snow else
                              annotate(frame.image, found, elapsed, rejected=rejected))
                    if regions is not None:
                        canvas = annotate_readings(canvas, regions)
                    if video.fresh(frame, time.monotonic_ns(), now_ros()):
                        consensus = proposed
                        if regions is not None:
                            report['regions'] = regions
                        if snow_objects is not None:
                            report['snow_objects'] = snow_objects
                            report['source_stamp_ns'] = str(frame.provenance['source_stamp_ns'])
                            found = snow_objects
                        publish(canvas, frame.provenance['source_stamp_ns'])
                        processed += 1
                        report['image_size'] = [frame.image.shape[1], frame.image.shape[0]]
                        report.update(state='LIVE', frames=processed, objects=len(found), inference_ms=round(elapsed, 1),
                                      rejected_detections=[dict(name=item['name'], reason=item['reason'],
                                          span_px=item['span_px'], limit_px=item['limit_px'],
                                          confidence=item['confidence'], corners=item['corners'].tolist()) for item in rejected],
                                      detections=[dict(name=item['name'], confidence=round(item['confidence'], 4)) for item in found])
                    else:
                        report.update(state='STALE', reason='inference_exceeded_freshness')
                if report['state'] != 'LIVE':
                    image = np.zeros((360, 640, 3), np.uint8)
                    cv2.putText(image, 'NO FRESH RECOGNITION', (20, 170), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 180, 255), 2)
                    publish(image, now_ros())
                report['errors'] = errors[:1]
                status.publish(String(data=json.dumps(report)))
                stop.wait(max(.01, .5 - (time.monotonic() - started)))
        except Exception as error:
            errors.append(type(error).__name__)
            node.get_logger().error('Preview failed: ' + type(error).__name__)
            stop.set()

    workers = [threading.Thread(target=decode, daemon=True), threading.Thread(target=process, daemon=True)]
    for worker in workers:
        worker.start()
    try:
        while rclpy.ok() and not stop.is_set():
            rclpy.spin_once(node, timeout_sec=.02)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=3)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
