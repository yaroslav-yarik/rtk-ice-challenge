"""Passive inspection display input; no SDK, camera subscription or motor commands."""
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import time
import uuid
from inspection_assembler import InspectionAssembler


class Inspections:
    def __init__(self, state_file=None):
        self.records = []
        self.session_id = str(uuid.uuid4())
        self.assembler = InspectionAssembler()
        self.state_file = Path(state_file) if state_file else None
        self.boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip() if self.state_file and os.name != 'nt' else 'test-boot'
        if self.state_file and self.state_file.exists():
            saved = json.loads(self.state_file.read_text(encoding='utf-8'))
            if saved['boot_id'] == self.boot_id:
                if saved.get('version',1)<2:
                    # Old automatic negatives had no coverage evidence. Manual results
                    # and positive species observations preserve their original meaning.
                    for card in saved['assemblies']:
                        if card['fields'].get('animal')=='нет':card['fields'].pop('animal')
                    for record in saved['records']:
                        if record['inspection_id'].startswith('auto-') and record.get('animal')=='нет':
                            record['animal']=None
                            record['field_times'].pop('animal',None)
                            record['field_versions'].pop('animal',None)
                self.assembler = InspectionAssembler(saved['assemblies'])
                self.records, self.session_id = saved['records'], saved['session_id']
                if len(self.records) > 4:
                    raise ValueError('Invalid saved inspection count')
            else:
                archive = self.state_file.with_name('previous-'+str(uuid.uuid4()))
                self._write(archive.with_suffix('.json'),json.dumps(saved,ensure_ascii=False,indent=2))
                self._write(archive.with_suffix('.txt'),self._report(saved['records']))
        if self.state_file:
            # Recover the derived text from the committed JSON even after a power loss.
            self.save()

    def observe(self, report, now):
        candidate = deepcopy(self.assembler)
        updates = candidate.observe(report, now)
        previous = self.assembler
        self.assembler = candidate
        try:
            for update in updates:
                self.receive(json.dumps(update, ensure_ascii=False), now)
        except (ValueError, OSError):
            self.assembler = previous
            raise
        return bool(updates)

    def reset(self):
        if self.state_file and self.state_file.exists():
            archive = self.state_file.with_name('previous-'+self.session_id+'.json')
            archive.write_bytes(self.state_file.read_bytes())
        previous = self.records, self.session_id, self.assembler
        self.records, self.session_id, self.assembler = [], str(uuid.uuid4()), InspectionAssembler()
        try:
            self.save()
        except OSError:
            self.records, self.session_id, self.assembler = previous
            raise

    def save(self):
        if not self.state_file:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = dict(version=2, boot_id=self.boot_id, session_id=self.session_id, records=self.records,
                    assemblies=self.assembler.saved())
        report = self.state_file.with_name('report.txt')
        old = report.read_text(encoding='utf-8') if report.exists() else None
        self._write(report, self._report(self.records))
        try:
            # The JSON rename is the commit point. If it fails, put back its derived view.
            self._write(self.state_file, json.dumps(data,ensure_ascii=False,indent=2)+'\n')
        except OSError:
            if old is None:
                report.unlink(missing_ok=True)
            else:
                self._write(report,old)
            raise

    @staticmethod
    def _report(records):
        text=[]
        for i in range(4):
            record=records[i] if i<len(records) else {}
            text.append('Арматура №'+str(i+1))
            text.extend(label+': '+(record.get(field) or 'не определено') for label,field in
                        [('Табличка','plate'),('Маркер','marker'),('Манометр','gauge'),('Животное','animal')])
            text.append('')
        return '\n'.join(text)

    @staticmethod
    def _write(path,content):
        temporary=path.with_suffix(path.suffix+'.new')
        with temporary.open('w',encoding='utf-8') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)

    def receive(self, payload, now):
        if len(payload.encode('utf-8')) > 8192:
            raise ValueError('Inspection message too large')
        data = json.loads(payload)
        if not isinstance(data, dict) or set(data) - {'inspection_id', 'plate', 'marker', 'gauge', 'animal'}:
            raise ValueError('Unexpected inspection fields')
        identity = data.get('inspection_id')
        if not isinstance(identity, str) or not 1 <= len(identity) <= 80 or not identity.isprintable():
            raise ValueError('Printable inspection_id required')
        values = {}
        for field in ('plate', 'marker', 'gauge', 'animal'):
            if field not in data:
                continue
            value = data[field]
            if value is None:
                values[field] = None
                continue
            if not isinstance(value, str) or not 1 <= len(value) <= 80 or not value.isprintable():
                raise ValueError('Inspection values must be single-line text or null')
            values[field] = value
        if not math.isfinite(now):
            raise ValueError('Invalid monotonic time')
        previous = deepcopy(self.records) if self.state_file else None
        record = next((r for r in self.records if r['inspection_id'] == identity), None)
        if record is None:
            if len(self.records) == 4:
                raise ValueError('Four inspections already present; new attempt needs a fresh display session')
            record = dict(inspection_id=identity, number=len(self.records) + 1, started=now,
                          plate=None, marker=None, gauge=None, animal=None, field_times={}, field_versions={})
            self.records.append(record)
        for field, value in values.items():
            if record[field] != value:
                record['field_times'][field] = now
                record['field_versions'][field] = record['field_versions'].get(field, 0)+1
        record.update(values)
        try:
            self.save()
        except OSError:
            if previous is not None:self.records=previous
            raise

    def snapshot(self, now):
        records = [dict(number=r['number'], inspection_id=r['inspection_id'],
                                 age_ms=max(0, round((now-r['started']) * 1000)),
                                 field_age_ms={k:max(0,round((now-t)*1000)) for k,t in r['field_times'].items()},
                                 field_versions=dict(r['field_versions']),
                                 **{key: r[key] for key in ('plate', 'marker', 'gauge', 'animal')})
                            for r in self.records]
        for number in range(len(records)+1, 5):
            records.append(dict(number=number, inspection_id='pending-'+str(number), age_ms=None,
                                field_age_ms={}, field_versions={}, plate=None, marker=None, gauge=None, animal=None))
        return {'session_id': self.session_id, 'records': records,
                'identity_mode':'plate_and_marker_pair', 'rejected_fifth': self.assembler.rejected_fifth}


def main():
    import argparse
    import rclpy
    from rclpy.node import Node
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import QoSProfile, DurabilityPolicy
    from std_msgs.msg import String
    from std_srvs.srv import Trigger
    rclpy.init()
    node = Node('inspection_display', start_parameter_services=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    args = parser.parse_args()
    state = Inspections(args.state)
    publisher = node.create_publisher(String, '/inspection/state',
        QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))

    def publish():
        publisher.publish(String(data=json.dumps(state.snapshot(time.monotonic()), ensure_ascii=False)))

    def receive(message):
        try:
            state.receive(message.data, time.monotonic())
        except (OSError, ValueError, TypeError) as error:
            node.get_logger().warning(str(error))
            return
        publish()

    def vision(message):
        try:
            if len(message.data.encode('utf-8')) > 2_000_000:
                raise ValueError('Vision status too large')
            if state.observe(json.loads(message.data), time.monotonic()):
                publish()
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            node.get_logger().warning('Rejected vision status: '+str(error))

    def reset(request, response):
        try:
            state.reset()
            publish()
            response.success = True
            response.message = 'Арматуры сброшены. Начат новый отчёт.'
        except OSError as error:
            node.get_logger().error('Inspection reset failed: '+str(error))
            response.success = False
            response.message = 'Не удалось сохранить сброс отчёта'
        return response

    node.create_service(Trigger, '/inspection/reset', reset)
    node.create_subscription(String, '/inspection/result', receive, 10)
    node.create_subscription(String, '/vision/status', vision, 1)
    node.create_timer(1., publish)
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
