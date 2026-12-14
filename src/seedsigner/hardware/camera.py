"""Cross-platform camera abstraction with interchangeable backends.

On Raspberry Pi systems this uses ``picamera`` when available (matching the
known-good dev-branch behavior). On desktop/other platforms it falls back to
OpenCV. All callers use the same `Camera` interface.
"""

import io
import logging
import time

from PIL import Image, ImageOps

from seedsigner.hardware.io_config import get_hardware_pin_mapping, runtime_profile_to_hardware_profile
from seedsigner.models.settings import Settings, SettingsConstants
from seedsigner.models.singleton import Singleton


logger = logging.getLogger(__name__)

# 2x2 binned sensor mode of the OV5647: the full field of view at half the resolution
PICAMERA_BINNED_RESOLUTION = (1296, 972)


class CameraConnectionError(Exception):
    pass



class Camera(Singleton):
    """Singleton wrapper around PiCamera/OpenCV camera access."""

    _video_stream = None
    _capture = None
    _preview_frames = None
    _camera_rotation = None
    _camera_index = 0
    _runtime_profile = "desktop"
    _hardware_camera_config = None

    @staticmethod
    def _is_luckfox_profile(runtime_profile: str) -> bool:
        return runtime_profile in {"luckfox_22", "luckfox_40", "luckfox_pi"}

    @staticmethod
    def _is_raspberry_pi_profile(runtime_profile: str) -> bool:
        return runtime_profile in {"rpi_26", "rpi_40"}

    @classmethod
    def _get_hardware_camera_config(cls):
        runtime_profile = Settings.RUNTIME_PROFILE
        hardware_profile = runtime_profile_to_hardware_profile(runtime_profile)
        if not hardware_profile:
            return None
        try:
            mapping = get_hardware_pin_mapping(hardware_profile)
        except Exception:
            return None
        camera = mapping.get("camera")
        if not camera:
            return None
        config = dict(camera)
        resolution = config.get("resolution")
        if isinstance(resolution, list) and len(resolution) == 2:
            config["resolution"] = (int(resolution[0]), int(resolution[1]))
        return config

    @staticmethod
    def list_cameras() -> list[tuple[int, str]]:
        """Return available camera devices as ``(index, name)`` tuples."""
        options: list[tuple[int, str]] = []
        try:
            import pygame  # type: ignore

            pygame.camera.init()
            devices = pygame.camera.list_cameras()
            for i, dev in enumerate(devices):
                name = dev if isinstance(dev, str) else str(dev)
                options.append((i, name))
            pygame.camera.quit()
        except Exception:
            try:
                import cv2  # type: ignore

                i = 0
                consecutive_failures = 0
                while consecutive_failures < 3:
                    cap = None
                    try:
                        cap = cv2.VideoCapture(i)
                        if cap is not None and cap.isOpened():
                            options.append((i, f"Camera {i}"))
                            consecutive_failures = 0
                        else:
                            consecutive_failures += 1
                    except Exception:
                        consecutive_failures += 1
                    finally:
                        if cap is not None:
                            cap.release()
                    i += 1
            except Exception:
                pass

        if not options:
            options = SettingsConstants.ALL_CAMERA_DEVICES
        return options

    @classmethod
    def get_instance(cls):
        """Return the singleton camera instance."""
        if cls._instance is None:
            cls._instance = cls.__new__(cls)
        cls._instance._camera_rotation = int(
            Settings.get_instance().get_value(SettingsConstants.SETTING__CAMERA_ROTATION)
        )
        idx = Settings.get_instance().get_value(
            SettingsConstants.SETTING__CAMERA_DEVICE,
            default_if_none=True,
        )
        cls._instance._camera_index = int(idx) if idx is not None else 0
        cls._instance._runtime_profile = Settings.RUNTIME_PROFILE
        cls._instance._hardware_camera_config = cls._get_hardware_camera_config()
        return cls._instance

    def start_video_stream_mode(self, resolution=(512, 384), framerate=12, format="bgr"):
        """Begin streaming frames from the active backend."""
        from seedsigner.hardware.pivideostream import VideoStream

        if self._video_stream is not None:
            self.stop_video_stream_mode()

        prefer_v4l2 = self._is_luckfox_profile(self._runtime_profile)
        stream_resolution = resolution
        stream_framerate = framerate
        stream_camera_config = dict(self._hardware_camera_config or {})
        # Prefer board-specific io_config camera settings over generic caller
        # defaults when present so profile tuning stays centralized.
        if stream_camera_config.get("resolution"):
            stream_resolution = tuple(stream_camera_config["resolution"])
        if stream_camera_config.get("framerate"):
            stream_framerate = int(stream_camera_config["framerate"])
        if prefer_v4l2:
            stream_camera_config["resolution"] = tuple(stream_resolution)

        try:
            self._video_stream = VideoStream(
                resolution=stream_resolution,
                framerate=stream_framerate,
                format=format,
                device_index=self._camera_index,
                camera_config=stream_camera_config,
                prefer_v4l2=prefer_v4l2,
            )
            self._video_stream.start()
        except Exception as e:
            self._video_stream = None
            if type(e).__module__.split(".")[0] in ("picamera", "picamera2"):
                # This error most often occurs because the camera connection is loose
                raise CameraConnectionError()
            raise

    def read_video_stream(self, as_image=False, preview=False, greyscale=True):
        """Read the most recent frame from stream mode."""
        if not self._video_stream:
            raise Exception("Must call start_video_stream_mode first.")
        try:
            frame = self._video_stream.read(preview=preview, display=as_image and not preview)
        except TypeError:
            # Preserve compatibility with simple test doubles/backends that
            # still expose the legacy no-argument read() signature.
            frame = self._video_stream.read()
        if (
            frame is not None
            and not as_image
            and greyscale
            and self._is_raspberry_pi_profile(self._runtime_profile)
        ):
            if isinstance(frame, Image.Image):
                frame = frame.convert("L").convert("RGB")
            elif getattr(frame, "ndim", None) == 3:
                # Collapse to a single channel to reduce CPU/memory pressure on Pi.
                frame = frame[:, :, 1]
        if not as_image:
            return frame
        if frame is not None:
            if isinstance(frame, Image.Image):
                image = frame
                if greyscale and self._is_raspberry_pi_profile(self._runtime_profile):
                    image = image.convert("L").convert("RGB")
            elif getattr(frame, "ndim", None) == 2:
                image = Image.fromarray(frame.astype("uint8"), "L").convert("RGB")
            elif greyscale and self._is_raspberry_pi_profile(self._runtime_profile):
                # Preserve the faster single-channel shortcut for non-image
                # consumers, but use a proper luminance conversion for display
                # and stored image captures.
                image = Image.fromarray(frame.astype("uint8"), "RGB").convert("L").convert("RGB")
            else:
                image = Image.fromarray(frame.astype("uint8"), "RGB")
            if preview and not self._is_raspberry_pi_profile(self._runtime_profile):
                # Keep preview rendering cheap and consistent even when the
                # backend falls back to the main stream.
                image = image.convert("L").convert("RGB")
            elif preview and greyscale and self._is_raspberry_pi_profile(self._runtime_profile):
                # The Pi grayscale fast path can look too dim in preview-only
                # screens. Stretch contrast for display without changing the
                # underlying frame data used elsewhere.
                image = ImageOps.autocontrast(image, cutoff=2)
            return image.rotate(90 + self._camera_rotation)
        return None

    def stop_video_stream_mode(self):
        """Stop stream mode and release stream resources."""
        if self._video_stream is not None:
            self._video_stream.stop()
            self._video_stream = None

    def start_single_frame_mode(self, resolution=(720, 480), framerate=24):
        """Prepare a backend for one-shot still capture."""
        if self._video_stream is not None:
            self.stop_video_stream_mode()
        if self._capture is not None:
            if hasattr(self._capture, "close"):
                self._capture.close()
            elif hasattr(self._capture, "release"):
                self._capture.release()
            elif hasattr(self._capture, "stop"):
                self._capture.stop()
            self._capture = None

        if self._is_luckfox_profile(self._runtime_profile):
            from seedsigner.hardware.pivideostream import VideoStream

            luckfox_config = dict(self._hardware_camera_config or {})
            luckfox_config["resolution"] = tuple(resolution)
            self._capture = VideoStream(
                resolution=luckfox_config["resolution"],
                framerate=6,
                device_index=self._camera_index,
                camera_config=luckfox_config,
                prefer_v4l2=True,
            )
            self._capture.start()
            return

        try:
            from picamera2 import Picamera2  # type: ignore

            self._capture = Picamera2()
            config = self._capture.create_still_configuration(
                main={"size": resolution, "format": "RGB888"}
            )
            self._capture.configure(config)
            self._capture.start()
            return
        except Exception:
            pass

        try:
            from picamera import PiCamera  # type: ignore
        except Exception:
            PiCamera = None

        if PiCamera is not None:
            # The legacy camera stack can fail once just after the camera was released
            # (VideoStream retries for the same reason), and can refuse the full
            # 2592x1944 sensor mode for lack of GPU memory (gpu_mem=64 on the Pi
            # images). Retry once, then use the 2x2 binned mode: same field of view.
            attempts = [resolution, resolution]
            if resolution[0] > PICAMERA_BINNED_RESOLUTION[0]:
                attempts.append(PICAMERA_BINNED_RESOLUTION)
            for attempt, size in enumerate(attempts):
                if attempt:
                    time.sleep(0.5)
                try:
                    self._capture = PiCamera(resolution=size, framerate=framerate)
                    self._capture.start_preview()
                    return
                except Exception as e:
                    logger.warning("PiCamera did not start at %sx%s: %r", size[0], size[1], e)
                    if self._capture is not None:
                        self._capture.close()
                        self._capture = None
                    error = e
            raise RuntimeError(f"PiCamera did not start: {error!r}") from error

        try:
            import cv2  # type: ignore
        except Exception as e:
            raise ModuleNotFoundError(
                "OpenCV is required for desktop camera support; install requirements-desktop.txt"
            ) from e

        self._capture = cv2.VideoCapture(self._camera_index)
        self._capture.set(cv2.CAP_PROP_FRAME_WIDTH, resolution[0])
        self._capture.set(cv2.CAP_PROP_FRAME_HEIGHT, resolution[1])

    def _uses_picamera(self) -> bool:
        """True for the legacy PiCamera backend: JPEG stills and a video port for previews."""
        return (hasattr(self._capture, "capture")
                and not hasattr(self._capture, "capture_array")
                and not (hasattr(self._capture, "read") and hasattr(self._capture, "stop")))

    def _capture_image(self):
        """One still from the active backend, before rotation, or None if it has no frame yet."""
        if self._capture is None:
            raise Exception("Must call start_single_frame_mode first.")

        image = None
        if hasattr(self._capture, "read") and hasattr(self._capture, "stop"):
            frame = self._capture.read()
            if frame is None:
                return None
            if isinstance(frame, Image.Image):
                image = frame
            elif getattr(frame, "ndim", None) == 2:
                image = Image.fromarray(frame.astype("uint8"), "L").convert("RGB")
            else:
                image = Image.fromarray(frame.astype("uint8"), "RGB")

        elif hasattr(self._capture, "capture_array"):
            frame = self._capture.capture_array()
            if getattr(frame, "ndim", None) == 2:
                image = Image.fromarray(frame.astype("uint8"), "L").convert("RGB")
            else:
                image = Image.fromarray(frame.astype("uint8"), "RGB")

        elif hasattr(self._capture, "capture"):
            image = Image.open(io.BytesIO(self.capture_jpeg()))

        else:
            import cv2  # type: ignore

            ret, frame = self._capture.read()
            if not ret:
                return None
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            image = Image.fromarray(frame.astype("uint8"), "RGB")

        return image

    def capture_frame(self):
        """Capture a single frame as a PIL image from the active backend."""
        image = self._capture_image()
        if image is None:
            return None
        if self._is_raspberry_pi_profile(self._runtime_profile):
            image = image.convert("L").convert("RGB")
        return image.rotate(90 + self._camera_rotation)

    def capture_jpeg(self) -> bytes:
        """
        Takes a still photo and returns it as JPEG data, to be decoded by `decode_frame()`.
        """
        if self._capture is None:
            raise Exception("Must call start_single_frame_mode first.")

        stream = io.BytesIO()
        if not self._uses_picamera():
            image = self._capture_image()
            if image is None:
                raise CameraConnectionError()
            image.convert("RGB").save(stream, format="JPEG", quality=95)
            return stream.getvalue()

        self._capture.shutter_speed = self._capture.exposure_speed
        self._capture.exposure_mode = "off"
        gains = self._capture.awb_gains
        self._capture.awb_mode = "off"
        self._capture.awb_gains = gains
        self._capture.capture(stream, format="jpeg")
        return stream.getvalue()

    def decode_frame(self, jpeg: bytes, expand=False, grayscale=False) -> Image.Image:
        """
        Upright image of a photo from `capture_jpeg()`. `grayscale` only decodes the
        luminance, about three times faster.
        """
        image = Image.open(io.BytesIO(jpeg))
        if grayscale:
            image.draft("L", image.size)
        return image.rotate(90 + self._camera_rotation, expand=expand)

    def read_single_frame_preview(self, resolution=(320, 240)):
        """
        Returns a downscaled frame of the camera opened by start_single_frame_mode, with
        the same field of view as `capture_jpeg()`, so that the still matches the preview.
        """
        if self._capture is None:
            raise Exception("Must call start_single_frame_mode first.")

        if not self._uses_picamera():
            frame = self._capture_image()
            if frame is None:
                frame = Image.new("RGB", resolution)
            else:
                frame = frame.convert("RGB")
                frame.thumbnail(resolution)
            return frame.rotate(90 + self._camera_rotation, expand=True)

        if self._preview_frames is None:
            self._preview_stream = io.BytesIO()
            self._preview_frames = self._capture.capture_continuous(
                self._preview_stream, format="rgb", use_video_port=True, resize=resolution)
            self._preview_resolution = resolution

        next(self._preview_frames)
        frame = Image.frombytes("RGB", self._preview_resolution, self._preview_stream.getvalue())
        self._preview_stream.seek(0)
        self._preview_stream.truncate()
        return frame.rotate(90 + self._camera_rotation, expand=True)

    def stop_single_frame_mode(self):
        """Release single-frame backend resources."""
        if self._preview_frames is not None:
            self._preview_frames.close()
            self._preview_frames = None
        if self._capture is not None:
            if hasattr(self._capture, "close"):
                self._capture.close()
            elif hasattr(self._capture, "release"):
                self._capture.release()
            elif hasattr(self._capture, "stop"):
                self._capture.stop()
            self._capture = None
