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
