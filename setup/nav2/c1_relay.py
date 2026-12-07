"""One-way, one-type ROS relay: physical /scan (domain 42) -> viewer (43).

No wildcard discovery, services, parameters, TF or reverse path are forwarded.
"""
import rclpy
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import LaserScan


def run():
    source, destination = Context(), Context()
    rclpy.init(context=source, domain_id=42, signal_handler_options=SignalHandlerOptions.NO)
    rclpy.init(context=destination, domain_id=43, signal_handler_options=SignalHandlerOptions.NO)
    reader = Node('rtk_c1_export', context=source)
    writer = Node('rtk_c1_import', context=destination)
    publisher = writer.create_publisher(LaserScan, '/scan', qos_profile_sensor_data)
    subscription = reader.create_subscription(LaserScan, '/scan', publisher.publish, qos_profile_sensor_data)
    source_executor = SingleThreadedExecutor(context=source)
    destination_executor = SingleThreadedExecutor(context=destination)
    source_executor.add_node(reader)
    destination_executor.add_node(writer)
    try:
        while source.ok() and destination.ok():
            source_executor.spin_once(timeout_sec=0.05)
            destination_executor.spin_once(timeout_sec=0)
    except KeyboardInterrupt:
        pass
    finally:
        source_executor.shutdown()
        destination_executor.shutdown()
        reader.destroy_node()
        writer.destroy_node()
        source.shutdown()
        destination.shutdown()


if __name__ == '__main__':
    run()
