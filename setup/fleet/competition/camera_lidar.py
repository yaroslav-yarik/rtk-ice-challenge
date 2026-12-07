"""Reuse the pinned Image panel and add chassis-relative lidar distances."""
from pathlib import Path


_SOURCE = Path(__file__).with_name("camera-lidar.js")
_START = b"=i;return(0,Q.k)((0,I.jsx)(W.n,{onError:t,"
_END = b"logError:l})})}),e.panelElement)}function jd"
_OVERLAY = (
    b"n==='image'&&/^\\/competition\\/[^/]+\\/snow\\//.test(location.pathname)"
    b"?(0,I.jsx)(RtkCameraLidarOverlay,{React:S,jsx:I.jsx,jsxs:I.jsxs}):null"
)


def patch_camera_lidar(image):
    if image.count(_START) != 1 or image.count(_END) != 1:
        raise ValueError("Unexpected archived Image panel initializer")
    image = image.replace(_START, _START.replace(b"((0,I.jsx)", b"((0,I.jsxs)(I.Fragment,{children:[(0,I.jsx)"))
    image = image.replace(_END, _END.replace(b",e.panelElement", b"," + _OVERLAY + b"]}),e.panelElement"))
    return _SOURCE.read_bytes() + b"\n" + image
