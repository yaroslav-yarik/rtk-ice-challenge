"""Build the two competition views from the archived operator layout."""

from copy import deepcopy


LAYOUTS = {
    "city": "rtk-city-v1.json",
    "snow": "rtk-snow-v1.json",
}

_CAMERA = "Image!camera"
_SNOW_VISION = "Image!snow_vision"
_LIDAR = "3D!c1"
_FIELD = "Teleop!field"
_TELEOP = "Teleop!chassis"
_INSPECTION = "Teleop!inspection"
_SENSORS = "Teleop!sensors"


def _split(direction, percentage, first, second):
    return {"direction": direction, "splitPercentage": percentage, "first": first, "second": second}


def make_layout(original_dict, role):
    """Reuse camera and Teleop settings, with a live local scan in place of the old field."""
    if role not in LAYOUTS:
        raise ValueError(f"Unknown competition layout: {role}")

    source = original_dict["configById"]
    camera = deepcopy(source[_CAMERA])
    camera.update(lichtblickPanelTitle="Камера", scene={"enableStats": False})
    teleop = deepcopy(source[_TELEOP])
    teleop["lichtblickPanelTitle"] = "Ручное управление"
    lidar = {
        "lichtblickPanelTitle": "Скан лидара C1",
        "followTf": "laser",
        "followMode": "follow-pose",
        "cameraState": dict(distance=7, perspective=False, phi=0, thetaOffset=0, targetOffset=[0, 0, 0]),
        "topics": {"/scan": deepcopy(source[_LIDAR]["topics"]["/navigation/scan"])},
        "publish": {
            "type": "point",
            "poseTopic": "/disabled",
            "pointTopic": "/disabled",
            "poseEstimateTopic": "/disabled",
        },
    }
    camera["publish"] = deepcopy(lidar["publish"])
    configs = {_CAMERA: camera, _TELEOP: teleop}

    camera_panels = _CAMERA
    camera_height = 52
    if role == "snow":
        vision = deepcopy(camera)
        vision["lichtblickPanelTitle"] = "Распознавание"
        vision["imageMode"].update(imageTopic="/vision/preview/compressed", synchronize=False)
        vision["topics"] = {}
        configs[_SNOW_VISION] = vision
        camera_panels = _split("column", 50, _SNOW_VISION, _CAMERA)
        camera_height = 59
        camera["imageMode"]["imageTopic"] = "/s1/camera/video"
        # Image mode projects the scan when a measured CameraInfo and matching TF are available.
        camera["topics"]["/scan"] = deepcopy(source[_LIDAR]["topics"]["/navigation/scan"])
        scan_panel = _FIELD
        configs[_FIELD] = {"rtkTaskRole": "snow-field", "lichtblickPanelTitle": "Поле и лидар C1 · вид сверху"}
        task, title = _INSPECTION, "Манометры и животные"
    else:
        scan_panel = _LIDAR
        configs[_LIDAR] = lidar
        task, title = _SENSORS, "Дорожные знаки"
    configs[task] = {"rtkTaskRole": role, "lichtblickPanelTitle": title}
    layout = _split("row", 58, _split("column", camera_height, camera_panels, scan_panel),
                    _split("column", 52, _TELEOP, task))

    return {
        "configById": configs,
        "globalVariables": {},
        "userNodes": {},
        "playbackConfig": deepcopy(original_dict["playbackConfig"]),
        "layout": layout,
    }
