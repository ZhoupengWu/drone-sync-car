import cv2

class Marker:
    def __init__(self):
        self.detector = cv2.aruco.ArucoDetector(
            cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250),
            cv2.aruco.DetectorParameters(),
        )
        self.last_ids = set()

    def detect(self, frame, target_id=None, exclude_ids=()):
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        corners, ids, _ = self.detector.detectMarkers(gray)

        self.last_ids = set() if ids is None else {int(i) for i in ids.flatten()}

        if ids is None:
            return frame, None

        cv2.aruco.drawDetectedMarkers(frame, corners, ids)

        for c, i in zip(corners, ids.flatten()):
            if int(i) in exclude_ids:
                continue

            if target_id is not None and int(i) != target_id:
                continue

            pts = c[0]
            cx, cy = pts.mean(axis=0)

            return frame, {
                "id": int(i),
                "err_x": float((cx - w / 2) / (w / 2)),
                "err_y": float((cy - h / 2) / (h / 2)),
                "area": float(cv2.contourArea(pts)),
            }

        return frame, None
