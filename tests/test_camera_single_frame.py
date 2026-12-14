"""
The still-photo calls the handwritten seed reader makes on Camera: a live preview
(read_single_frame_preview), a photo as JPEG data (capture_jpeg) and its decoding
(decode_frame). The photo must show what the preview showed, on the legacy PiCamera
backend of the Pi images and on the backends that deliver decoded frames.
"""
import io
from importlib import import_module

import pytest
from PIL import Image

camera_module = import_module("seedsigner.hardware.camera")
Camera = camera_module.Camera

# Landscape 4:3 like the sensor: red left half, blue right half
RED, BLUE = (255, 0, 0), (0, 0, 255)


def sensor_image() -> Image.Image:
    image = Image.new("RGB", (400, 300), BLUE)
    image.paste(RED, (0, 0, 200, 300))
    return image


class FakePiCamera:
    """ The picamera.PiCamera calls Camera makes. """
    exposure_speed = 8000
    awb_gains = (1.5, 1.2)

    def __init__(self):
        self.preview_closed = False

    def capture(self, stream, format):
        sensor_image().save(stream, format="JPEG")

    def capture_continuous(self, stream, format, use_video_port, resize):
        def frames():
            try:
                while True:
                    stream.write(sensor_image().resize(resize).tobytes())
                    yield stream
            finally:
                self.preview_closed = True
        return frames()

    def close(self):
        pass


class FakeFrameStream:
    """ A backend that delivers decoded frames (VideoStream, as on Luckfox). """
    def __init__(self, frame):
        self.frame = frame

    def read(self):
        return self.frame

    def stop(self):
        pass


def camera_with(backend) -> Camera:
    camera = Camera.__new__(Camera)
    camera._capture = backend
    camera._camera_rotation = 0
    camera._runtime_profile = "desktop"
    return camera


def halves(image: Image.Image) -> tuple:
    """ Colors at the middle of the top and bottom quarters. """
    rgb = image.convert("RGB")
    return rgb.getpixel((rgb.width // 2, rgb.height // 4)), rgb.getpixel((rgb.width // 2, rgb.height * 3 // 4))


def assert_same_picture(preview: Image.Image, photo: Image.Image):
    assert preview.width * photo.height == preview.height * photo.width
    top, bottom = halves(photo)
    assert top != bottom
    for seen, taken in zip(halves(preview), halves(photo)):
        assert max(abs(a - b) for a, b in zip(seen, taken)) < 40


@pytest.mark.parametrize("backend", [FakePiCamera(), FakeFrameStream(sensor_image())], ids=["picamera", "frames"])
def test_photo_matches_preview(backend):
    camera = camera_with(backend)

    preview = camera.read_single_frame_preview((320, 240))
    photo = camera.decode_frame(camera.capture_jpeg(), expand=True, grayscale=False)

    assert preview.size == (240, 320)
    assert photo.size == (300, 400)
    assert_same_picture(preview, photo)


def test_grayscale_decoding_keeps_the_picture():
    camera = camera_with(FakePiCamera())

    photo = camera.decode_frame(camera.capture_jpeg(), expand=True, grayscale=True)

    assert photo.mode == "L"
    assert photo.size == (300, 400)


def test_stop_closes_the_picamera_preview():
    backend = FakePiCamera()
    camera = camera_with(backend)
    camera.read_single_frame_preview((320, 240))

    camera.stop_single_frame_mode()

    assert backend.preview_closed


def test_backend_without_a_frame_yet():
    camera = camera_with(FakeFrameStream(None))

    assert camera.read_single_frame_preview((320, 240)).size == (240, 320)
    with pytest.raises(camera_module.CameraConnectionError):
        camera.capture_jpeg()


class PiCameraModule:
    """ A picamera module whose PiCamera refuses the resolutions in `refused`. """
    def __init__(self, refused=(), fail_first=0):
        self.refused, self.fail_first, self.opened, self.closed = set(refused), fail_first, [], 0
        module = self

        class PiCamera(FakePiCamera):
            def __init__(self, resolution, framerate):
                if module.fail_first:
                    module.fail_first -= 1
                    raise RuntimeError("Failed to enable connection: Out of resources")
                if tuple(resolution) in module.refused:
                    raise RuntimeError("Failed to enable connection: Out of resources")
                super().__init__()
                module.opened.append(tuple(resolution))

            def start_preview(self):
                pass

            def close(self):
                module.closed += 1

        self.PiCamera = PiCamera


def start_with_picamera(monkeypatch, picamera, resolution=(2592, 1944)) -> Camera:
    monkeypatch.setitem(__import__("sys").modules, "picamera2", None)
    monkeypatch.setitem(__import__("sys").modules, "picamera", picamera)
    monkeypatch.setattr(camera_module.time, "sleep", lambda seconds: None)
    camera = camera_with(None)
    camera._video_stream = None
    camera.start_single_frame_mode(resolution=resolution, framerate=15)
    return camera


def test_picamera_that_fails_once_is_retried(monkeypatch):
    picamera = PiCameraModule(fail_first=1)
    start_with_picamera(monkeypatch, picamera)
    assert picamera.opened == [(2592, 1944)]


def test_full_resolution_refused_falls_back_to_the_binned_mode(monkeypatch):
    picamera = PiCameraModule(refused={(2592, 1944)})
    camera = start_with_picamera(monkeypatch, picamera)
    assert picamera.opened == [camera_module.PICAMERA_BINNED_RESOLUTION]
    # The photo still comes from the camera that opened
    assert Image.open(io.BytesIO(camera.capture_jpeg())).size == sensor_image().size


def test_small_resolution_is_not_lowered(monkeypatch):
    picamera = PiCameraModule(refused={(720, 480)})
    with pytest.raises(RuntimeError):
        start_with_picamera(monkeypatch, picamera, resolution=(720, 480))
    assert picamera.opened == []


def test_picamera_error_is_shown_instead_of_the_opencv_message(monkeypatch):
    picamera = PiCameraModule(refused={(2592, 1944), (1296, 972)})
    with pytest.raises(RuntimeError, match="PiCamera did not start: .*Out of resources"):
        start_with_picamera(monkeypatch, picamera)
    assert picamera.opened == []
