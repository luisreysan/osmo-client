"""Local face detection for choosing a target for the Osmo's native tracker."""

from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

FACE_DETECTION_AVAILABLE = find_spec("cv2") is not None


def tracking_box(x: float, y: float, width: float, height: float) -> tuple[float, float, float, float]:
    """A normalized centre and size, kept inside the image and above Mimo's size floor."""
    width, height = min(1, max(0.10, width)), min(1, max(0.10, height))
    x = min(max(x, width / 2), 1 - width / 2)
    y = min(max(y, height / 2), 1 - height / 2)
    return x, y, width, height


@lru_cache(maxsize=1)
def _detector():
    import cv2

    model = Path(__file__).with_name("face_detection_yunet_2023mar.onnx")
    if not hasattr(cv2, "FaceDetectorYN"):
        raise RuntimeError("This OpenCV installation does not include FaceDetectorYN")
    return cv2.FaceDetectorYN.create(str(model), "", (640, 640), score_threshold=0.72)


def find_face(frame) -> tuple[float, float, float, float] | None:
    """Return the face closest to the centre of the current live image."""
    import cv2
    import numpy as np

    image = frame.to_image().convert("RGB")
    image.thumbnail((960, 960))
    width, height = image.size
    bgr = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)
    try:
        detector = _detector()
        detector.setInputSize((width, height))
        _, faces = detector.detect(bgr)
    except cv2.error as error:
        raise RuntimeError("YuNet could not run") from error
    if faces is None:
        return None
    boxes = [(float((x + w / 2) / width), float((y + h / 2) / height), float(w / width), float(h / height))
             for x, y, w, h in faces[:, :4]]
    return tracking_box(*min(boxes, key=lambda box: (box[0] - 0.5)**2 + (box[1] - 0.5)**2))
