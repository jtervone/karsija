# Face model

karsija looks for faces with OpenCV's YuNet detector (`cv2.FaceDetectorYN`) when this folder holds
`face_detection_yunet_2023mar.onnx` (or `$KARSIJA_FACE_MODEL` names another path). Without it no faces are looked
for and shots are judged by the sharpness of the whole frame. A file here that cannot be read (such as the LFS
pointer below) counts as none: karsija says so once on stderr (*Kasvomallia … ei voi lukea*) and `karsija faces`
exits 1 with that message.

| | |
|---|---|
| Model | YuNet face detector, `face_detection_yunet_2023mar.onnx` (about 230 kB) |
| Source | [opencv/opencv_zoo](https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet) |
| Licence | MIT (see the `LICENSE` file next to the model in opencv_zoo); bundling it is allowed with its licence notice |

The model file and its licence are not in the repository yet. To add them, download both from opencv_zoo into this
folder as `face_detection_yunet_2023mar.onnx` and `LICENSE-yunet`. The model is stored with Git LFS there, so take
the file itself (the *raw* link), not the LFS pointer.
