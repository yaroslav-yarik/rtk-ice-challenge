"""Only explicit sensor telemetry, domain 42 -> 43; no commands or TF."""
import rclpy
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import BatteryState
from std_msgs.msg import Float64MultiArray
from diagnostic_msgs.msg import DiagnosticArray
from geometry_msgs.msg import Vector3Stamped


def main():
    source, destination = Context(), Context()
    rclpy.init(context=source, domain_id=42, signal_handler_options=SignalHandlerOptions.NO)
    rclpy.init(context=destination, domain_id=43, signal_handler_options=SignalHandlerOptions.NO)
    reader = Node('s1_telemetry_export', context=source)
    writer = Node('s1_telemetry_import', context=destination)
    for kind, incoming, outgoing in [
            (BatteryState, '/s1/battery', '/s1/battery'),
            (Float64MultiArray, '/s1/esc/rpm', '/s1/esc/rpm'),
            (Float64MultiArray, '/s1/sdk/imu_raw', '/s1/sdk/imu_raw'),
            *[(Vector3Stamped, '/s1/sdk/' + name, '/s1/sdk/' + name)
              for name in ('position_m', 'attitude_deg', 'velocity_world_mps', 'velocity_body_mps')],
            (DiagnosticArray, '/s1/driver_diagnostics', '/diagnostics')]:
        publisher = writer.create_publisher(kind, outgoing, 5)
        reader.create_subscription(kind, incoming, publisher.publish, 5)
    executor = SingleThreadedExecutor(context=source)
    executor.add_node(reader)
    try:
        while source.ok() and destination.ok():
            executor.spin_once(timeout_sec=0.05)
    except KeyboardInterrupt:
        pass
    finally:
        executor.shutdown()
        reader.destroy_node()
        writer.destroy_node()
        source.shutdown()
        destination.shutdown()


if __name__ == '__main__':
    main()
