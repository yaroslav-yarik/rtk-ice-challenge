"""SDK telemetry42 -> provisional laser pose/TF86. No SDK client or commands."""
import functools
from collections import deque
import math
import time
import rclpy
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.signals import SignalHandlerOptions
from geometry_msgs.msg import Vector3Stamped,TransformStamped
from nav_msgs.msg import Odometry
from tf2_ros import TransformBroadcaster
from dji_mapping_pose import MappingPose,aligned_attitude


def run():
    core=MappingPose();gids={};last={}
    positions,attitudes=deque(maxlen=10),deque(maxlen=20)
    source,destination=Context(),Context()
    rclpy.init(context=source,domain_id=42,signal_handler_options=SignalHandlerOptions.NO)
    rclpy.init(context=destination,domain_id=86,signal_handler_options=SignalHandlerOptions.NO)
    reader=Node('dji_mapping_reader',context=source)
    writer=Node('dji_mapping_pose',context=destination)
    publisher=writer.create_publisher(Odometry,'/corridor/odom',5)
    tf=TransformBroadcaster(writer)
    topics={'position':'position_m','attitude':'attitude_deg'}
    fault=None
    clock_offset=None

    def receive(name,message,info):
        nonlocal fault
        if fault:return
        identity=info['publisher_gid']
        gid=(identity['implementation_identifier'],bytes(identity['data'])) if identity else None
        if not gid or reader.count_publishers('/s1/sdk/'+topics[name])!=1 or (name in gids and gids[name]!=gid):
            fault='SDK source changed or multiple publishers';reader.get_logger().error(fault);return
        gids[name]=gid
        stamp=message.header.stamp.sec*10**9+message.header.stamp.nanosec
        values=[message.vector.x,message.vector.y,message.vector.z]
        if stamp<=last.get(name,0) or not all(math.isfinite(v) for v in values):
            fault='Invalid/repeated SDK sample';reader.get_logger().error(fault);return
        last[name]=stamp
        (positions if name=='position' else attitudes).append((stamp,values))

    for name,topic in topics.items():
        reader.create_subscription(Vector3Stamped,'/s1/sdk/'+topic,functools.partial(receive,name),5)

    def publish():
        nonlocal fault,clock_offset
        if fault:return
        wall=time.time_ns();offset=wall/1e9-time.monotonic()
        if clock_offset is not None and abs(offset-clock_offset)>.05:
            fault='Clock discontinuity';reader.get_logger().error(fault);return
        clock_offset=offset
        if not positions or len(attitudes)<2:return
        stamp,position=positions[0]
        if not -.05 <= (wall-stamp)/1e9 <= .2:
            positions.popleft();return
        attitude=aligned_attitude(stamp,attitudes)
        if attitude is None:return
        positions.popleft()
        try:
            x,y,yaw=core.update(stamp,position,attitude)
        except ValueError as error:
            fault=str(error);reader.get_logger().error(fault);return
        m=Odometry();m.header.stamp.sec,m.header.stamp.nanosec=divmod(stamp,10**9)
        m.header.frame_id='corridor_odom';m.child_frame_id='laser'
        m.pose.pose.position.x=x;m.pose.pose.position.y=y
        m.pose.pose.orientation.z=math.sin(yaw/2);m.pose.pose.orientation.w=math.cos(yaw/2)
        # Explicitly high unknown covariance: this pose-only mapping topic is not physical navigation.
        for i in range(6):m.pose.covariance[i*7]=100.;m.twist.covariance[i*7]=1e6
        publisher.publish(m)
        t=TransformStamped();t.header=m.header;t.child_frame_id='laser'
        t.transform.translation.x=x;t.transform.translation.y=y;t.transform.rotation=m.pose.pose.orientation
        tf.sendTransform(t)

    reader.create_timer(.01,publish)
    executor=SingleThreadedExecutor(context=source);executor.add_node(reader)
    try:executor.spin()
    except KeyboardInterrupt:pass
    finally:
        executor.shutdown();reader.destroy_node();writer.destroy_node();source.shutdown();destination.shutdown()


if __name__=='__main__':run()
