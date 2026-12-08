@echo off
rem X-Ray by faces: OpenCV and the two OpenCV Zoo models (YuNet, MIT; SFace, Apache-2.0).
cd /d "%~dp0"
.venv\Scripts\python -m pip install opencv-python
if not exist subgen\models mkdir subgen\models
curl -L -o subgen\models\face_detection_yunet_2023mar.onnx https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
curl -L -o subgen\models\face_recognition_sface_2021dec.onnx https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx
