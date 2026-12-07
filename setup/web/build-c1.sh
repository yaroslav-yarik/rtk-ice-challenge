#!/bin/bash
set -eo pipefail
source /opt/ros/lyrical/setup.bash
mkdir -p /home/rtk/rtkbot/ros2_ws_lyrical/src /home/rtk/rtkbot/ros2_ws_lyrical/cache
python3 - <<'PY'
import hashlib, pathlib, tarfile, urllib.request
revision = '34300099fadfc772965962dec837bf436706188f'
path = pathlib.Path('/home/rtk/rtkbot/ros2_ws_lyrical/cache/sllidar_ros2-' + revision + '.tar.gz')
if not path.exists():
    urllib.request.urlretrieve('https://codeload.github.com/Slamtec/sllidar_ros2/tar.gz/' + revision, path)
print('SLLIDAR_REVISION', revision, 'SHA256', hashlib.sha256(path.read_bytes()).hexdigest(), flush=True)
if hashlib.sha256(path.read_bytes()).hexdigest() != '6a57c289a235a37dce0b07ef6fdc3ee003e646140d3fdc982988e7bf652367a7':
    raise RuntimeError('SLAMTEC archive checksum mismatch')
with tarfile.open(path) as archive:
    archive.extractall('/home/rtk/rtkbot/ros2_ws_lyrical/src', filter='data')
cmake = pathlib.Path('/home/rtk/rtkbot/ros2_ws_lyrical/src/sllidar_ros2-' + revision + '/CMakeLists.txt')
text = cmake.read_text()
# Lyrical removed ament_target_dependencies; link exported CMake targets instead.
for target in ('sllidar_node', 'sllidar_client'):
    old = f'ament_target_dependencies({target}\n  rclcpp\n  std_srvs\n  sensor_msgs\n)'
    new = f'target_link_libraries({target} PRIVATE\n  rclcpp::rclcpp\n  ${{std_srvs_TARGETS}}\n  ${{sensor_msgs_TARGETS}}\n)'
    assert text.count(old) == 1, f'Unexpected upstream CMake block: {target}'
    text = text.replace(old, new)
assert 'ament_target_dependencies(' not in text
cmake.write_text(text)
PY
cd /home/rtk/rtkbot/ros2_ws_lyrical
export MAKEFLAGS=-j1
export CMAKE_BUILD_PARALLEL_LEVEL=1
colcon build --packages-select sllidar_ros2 --executor sequential \
  --cmake-args -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF -DCMAKE_CXX_STANDARD=20
test -f install/sllidar_ros2/share/sllidar_ros2/launch/sllidar_c1_launch.py
echo C1_DRIVER_BUILT_NOT_STARTED
