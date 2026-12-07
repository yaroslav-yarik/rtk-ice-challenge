"""ROS43 camera controls. Reuses the passive recorder/exporter; never owns SDK or motors."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque

import av
import rclpy
from rclpy.node import Node
from std_srvs.srv import Trigger
from h264 import prepare, picture_number


class CameraFiles:
    def __init__(self, root, published):
        self.root, self.published = Path(root), Path(published)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.published.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.frames, self.parameters = deque(), {}
        self.frame_bytes = 0
        self.arrival = self.source_age = 0.
        self.last_stamp = self.sequence = self.publisher = self.picture = None
        self.recorder = self.job = None
        self.worker = None
        self.snapshot_worker = None
        self.folder = None
        self.closing = False
        self.state, self.error = 'idle', ''
        self.last_video = self.last_snapshot = ''
        self.snapshot_busy = False

    def invalidate(self):
        with self.lock:
            self.frames.clear()
            self.parameters.clear()
            self.frame_bytes = 0
            self.last_stamp = self.sequence = self.publisher = self.picture = None

    def receive(self, data, stamp_ns, now_ns, publisher=None, sequence=None):
        with self.lock:
            age = (now_ns-stamp_ns)/1e9
            arrival = time.monotonic()
            if not -.05 <= age <= .5:
                self.invalidate()
                return
            if self.last_stamp is not None and (publisher != self.publisher or
                    not 0 < stamp_ns-self.last_stamp <= 150_000_000 or
                    not 0 <= arrival-self.arrival <= .15 or
                    (self.sequence is not None and sequence != self.sequence+1)):
                self.invalidate()
            try:
                packet, key = prepare(data, self.parameters)
            except ValueError:
                self.invalidate()
                raise
            if packet is None:
                return
            if key:
                self.frames.clear()
                self.frame_bytes = 0
            # Cyclone DDS may omit publication sequence numbers. Validate the source
            # H264 reference frame counter itself in that case; never join broken GOPs.
            picture=picture_number(packet,self.parameters) if sequence is None else None
            if not key:
                if not self.frames:return
                if sequence is None and (picture is None or self.picture is None or
                        picture[1]!=self.picture[1] or picture[0]!=(self.picture[0]+1)%picture[1]):
                    self.invalidate()
                    return
            if self.frame_bytes+len(packet) > 4*1024*1024 or len(self.frames) >= 90:
                self.invalidate()
                return
            self.frames.append(packet)
            self.frame_bytes += len(packet)
            self.arrival, self.source_age = arrival, max(0., age)
            self.last_stamp, self.publisher, self.sequence = stamp_ns, publisher, sequence
            self.picture=picture

    def status(self):
        with self.lock:
            return dict(state=self.state, error=self.error, last_video=self.last_video,
                        last_snapshot=self.last_snapshot, snapshot_busy=self.snapshot_busy)

    def fresh(self):
        return bool(self.frames and 0 <= time.monotonic()-self.arrival < .5-self.source_age)

    def start(self):
        with self.lock:
            if self.closing or self.state in ('recording','processing'):
                raise RuntimeError('Запись уже идёт или обрабатывается')
            if not self.fresh():
                raise RuntimeError('Нет свежего видео камеры')
            if shutil.disk_usage(self.root).free < 1024**3:
                raise RuntimeError('Для записи нужен минимум 1 ГБ свободного места')
            self.folder = self.root/('run-'+time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())+'-'+uuid.uuid4().hex[:8])
            with (self.root/(self.folder.name+'.log')).open('x') as log:
                self.recorder = subprocess.Popen([sys.executable, str(Path(__file__).with_name('record_odometry.py')),
                    '--camera','--seconds','3600','--output',str(self.folder)], stdout=log, stderr=subprocess.STDOUT)
            self.state, self.error = 'recording', ''
            self.worker = threading.Thread(target=self.finish_recording, args=(self.recorder,self.folder), daemon=True)
            self.worker.start()
        return self.status()

    def stop(self):
        with self.lock:
            if self.state != 'recording':
                raise RuntimeError('Запись сейчас не идёт')
            self.state = 'processing'
            self.recorder.send_signal(signal.SIGTERM)
        return self.status()

    def run_job(self, args):
        with self.lock:
            if self.closing:
                raise RuntimeError('Сервис завершается')
            self.job = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            job = self.job
        _, errors = job.communicate()
        if job.returncode:
            raise RuntimeError('Обработка видео не завершилась: '+errors.decode(errors='replace')[-300:])

    def finish_recording(self, recorder, folder):
        try:
            if recorder.wait() != 0:
                raise RuntimeError('Recorder завершился с ошибкой; исходная запись сохранена')
            with self.lock:
                if self.closing:
                    return
                self.state = 'processing'
            metadata = json.loads((folder/'recording.json').read_text())
            if not metadata['complete']:
                raise RuntimeError('Исходная запись не завершена')
            size = sum(p.stat().st_size for p in (folder/'domain43').glob('*') if p.is_file())
            if shutil.disk_usage(self.root).free < size*3.5+512*1024**2:
                raise RuntimeError('Мало места для MP4; rosbag сохранён')
            self.run_job([sys.executable,str(Path(__file__).with_name('export_dataset.py')),
                          '--bag',str(folder/'domain43'),'--output',str(folder/'export'),'--jpeg-every','0'])
            self.run_job([sys.executable,str(Path(__file__).with_name('dataset_preview.py')),'--export',str(folder/'export')])
            name = folder.name+'.mp4'
            partial = self.published/(name+'.partial')
            shutil.copyfile(folder/'export/preview.mp4', partial)
            partial.chmod(0o640)
            partial.rename(self.published/name)
            with self.lock:
                self.last_video, self.state = '/capture-files/'+name, 'idle'
        except Exception as error:
            with self.lock:
                self.error, self.state = str(error), 'error'

    def snapshot(self):
        with self.lock:
            if self.closing or self.snapshot_busy or not self.fresh():
                raise RuntimeError('Нет свежего кадра или снимок уже обрабатывается')
            packets = tuple(self.frames)
            self.error = ""
            self.snapshot_busy = True
            self.snapshot_worker = threading.Thread(target=self.save_snapshot, args=(packets,), daemon=True)
            self.snapshot_worker.start()
        return self.status()

    def save_snapshot(self, packets):
        try:
            if shutil.disk_usage(self.published).free < 64*1024**2:
                raise RuntimeError('Мало места для снимка')
            decoder = av.CodecContext.create('h264','r')
            decoder.thread_count = 1
            image = None
            for data in packets:
                frames = decoder.decode(av.Packet(data))
                if frames:
                    image = frames[-1]
            if image is None:
                raise RuntimeError('Не удалось декодировать свежий кадр')
            name = 'snapshot-'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8]+'.jpg'
            temporary = self.published/(name+'.partial')
            image.to_image().save(temporary,format='JPEG',quality=95)
            temporary.chmod(0o640)
            temporary.rename(self.published/name)
            with self.lock:
                self.last_snapshot = '/capture-files/'+name
        except Exception as error:
            with self.lock:
                self.error = str(error)
        finally:
            with self.lock:
                self.snapshot_busy = False

    def close(self):
        with self.lock:
            self.closing = True
            processes = [p for p in (self.recorder,self.job) if p is not None and p.poll() is None]
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
        for worker in (self.worker,self.snapshot_worker):
            if worker:
                worker.join(timeout=2)


class CameraControl(Node):
    def __init__(self):
        from foxglove_msgs.msg import CompressedVideo
        super().__init__('s1_camera_controls')
        self.files = CameraFiles('/home/rtk/rtkbot/private/captures','/var/www/rtk-captures')
        self.create_subscription(CompressedVideo,'/s1/camera/video',self.receive,4)
        for name, handler in [('status',self.files.status),('record/start',self.files.start),
                              ('record/stop',self.files.stop),('snapshot',self.files.snapshot)]:
            def call(request,response,handler=handler):
                try:
                    response.message=json.dumps(handler(),ensure_ascii=False)
                    response.success=True
                except Exception as error:
                    response.message=str(error);response.success=False
                return response
            self.create_service(Trigger,'/camera/'+name,call)

    def receive(self,message,info):
        gid = info.get('publisher_gid') if isinstance(info,dict) else getattr(info,'publisher_gid',None)
        gid=gid.get('data') if isinstance(gid,dict) else getattr(gid,'data',gid)
        sequence = info.get('publication_sequence_number') if isinstance(info,dict) else getattr(info,'publication_sequence_number',None)
        if type(sequence) is not int or not 1<=sequence<2**63:sequence=None
        if message.format!='h264' or message.frame_id!='s1_camera_optical_frame' or self.count_publishers('/s1/camera/video')!=1 or gid is None:
            self.files.invalidate()
            return
        try:
            publisher=bytes(gid)
            if not publisher or not any(publisher):
                self.files.invalidate()
                return
            self.files.receive(bytes(message.data),message.timestamp.sec*10**9+message.timestamp.nanosec,self.get_clock().now().nanoseconds,publisher,sequence)
        except (TypeError, ValueError):
            self.files.invalidate()


def main():
    if os.environ.get('ROS_DOMAIN_ID')!='43':
        raise RuntimeError('Camera services require ROS domain43')
    rclpy.init();node=CameraControl()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.files.close();node.destroy_node()
        if rclpy.ok():rclpy.shutdown()


if __name__=='__main__':main()
