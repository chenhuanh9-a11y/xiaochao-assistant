"""Display RGBA reuse. Synthetic arrays only; not an end-to-end pixel timer."""
from types import SimpleNamespace
import unittest

import numpy as np

from client_live_runtime import LiveRuntime
from shared_structure_display import readonly_display_rgba, structure_display_layer


def _bgra(height, width, *, blue=10, green=20, red=30, alpha=255):
    pixels = np.empty((height, width, 4), np.uint8)
    pixels[..., 0] = blue
    pixels[..., 1] = green
    pixels[..., 2] = red
    pixels[..., 3] = alpha
    return pixels


def _immutable(array):
    return np.frombuffer(np.ascontiguousarray(array).tobytes(order="C"), dtype=array.dtype).reshape(array.shape)


def _native_layer(pixels):
    bgra = _immutable(pixels)
    rgba = _immutable(np.ascontiguousarray(bgra[..., [2, 1, 0, 3]]))
    return dict(pixels=bgra, rgbaPixels=rgba)


class ReadonlyDisplayRgbaTests(unittest.TestCase):
    def test_structure_layer_without_rgba_cache_copies_the_channel_swap(self):
        mask = np.zeros((12, 9), np.uint8)
        mask[2:8, 1:7] = 1
        reference = SimpleNamespace(shape=mask.shape, clean_mask=mask, path="synthetic.npz", metadata={
            "binding": {"mapId": "synthetic", "floor": "1"}, "sourceClass": "shared"})
        layer = structure_display_layer(reference)
        self.assertNotIn("rgbaPixels", layer)
        rgba = readonly_display_rgba(layer)
        self.assertIsNot(rgba, layer["pixels"])
        self.assertFalse(rgba.flags.writeable)
        occupied = mask != 0
        self.assertTrue(np.all(rgba[occupied] == np.array([238, 228, 218, 255], np.uint8)))
        self.assertTrue(np.all(rgba[~occupied] == 0))
        again = readonly_display_rgba(layer)
        self.assertIsNot(again, rgba)

    def test_permanent_readonly_rgba_is_reused_when_the_sample_matches(self):
        layer = _native_layer(_bgra(48, 36))
        reused = readonly_display_rgba(layer)
        self.assertIs(reused, layer["rgbaPixels"])
        self.assertIs(LiveRuntime._display_rgba(layer), layer["rgbaPixels"])
        with self.assertRaises(ValueError):
            reused.setflags(write=True)
        np.testing.assert_array_equal(reused, layer["pixels"][..., [2, 1, 0, 3]])

    def test_large_native_layer_reuses_the_same_buffer(self):
        layer = _native_layer(_bgra(200, 320))
        self.assertGreater(layer["pixels"].size, 64 * 64)
        self.assertIs(readonly_display_rgba(layer), layer["rgbaPixels"])

    def test_stride_mismatch_copies_the_real_swap(self):
        pixels = _bgra(200, 320)
        layer = _native_layer(pixels)
        cached = layer["rgbaPixels"].copy()
        cached[16, 16] = (1, 2, 3, 4)
        immutable = _immutable(cached)
        layer["rgbaPixels"] = immutable
        rgba = readonly_display_rgba(layer)
        self.assertIsNot(rgba, immutable)
        self.assertFalse(rgba.flags.writeable)
        np.testing.assert_array_equal(rgba, layer["pixels"][..., [2, 1, 0, 3]])

    def test_writable_or_owned_readonly_cache_is_not_shared(self):
        pixels = _bgra(8, 8)
        swapped = np.ascontiguousarray(pixels[:, :, [2, 1, 0, 3]])
        writable = readonly_display_rgba(dict(pixels=pixels, rgbaPixels=swapped))
        self.assertIsNot(writable, swapped)
        owned = swapped.copy()
        owned.setflags(write=False)
        copied = readonly_display_rgba(dict(pixels=pixels, rgbaPixels=owned))
        self.assertIsNot(copied, owned)
        owned.setflags(write=True)
        owned[0, 0] = (9, 9, 9, 9)
        self.assertFalse(np.array_equal(copied[0, 0], owned[0, 0]))

    def test_readonly_view_of_a_writable_base_is_not_shared(self):
        pixels = _bgra(8, 8, blue=11, green=22, red=33, alpha=44)
        base = np.ascontiguousarray(pixels[:, :, [2, 1, 0, 3]])
        view = base[::-1, ::-1][::-1, ::-1]
        view.setflags(write=False)
        self.assertFalse(view.flags.writeable)
        self.assertFalse(view.flags.owndata)
        rgba = readonly_display_rgba(dict(pixels=pixels, rgbaPixels=view))
        self.assertIsNot(rgba, view)
        base[0, 0] = (7, 7, 7, 7)
        self.assertEqual(rgba[0, 0].tolist(), [33, 22, 11, 44])

    def test_noncontiguous_immutable_slice_is_copied(self):
        pixels = _bgra(6, 5)
        swapped = np.ascontiguousarray(pixels[:, :, [2, 1, 0, 3]])
        wide = np.zeros((6, 5, 8), np.uint8)
        wide[..., 1:5] = swapped
        view = _immutable(wide)[..., 1:5]
        self.assertFalse(view.flags.c_contiguous)
        self.assertFalse(view.flags.writeable)
        np.testing.assert_array_equal(view, swapped)
        rgba = readonly_display_rgba(dict(pixels=pixels, rgbaPixels=view))
        self.assertIsNot(rgba, view)
        self.assertTrue(rgba.flags.c_contiguous)
        np.testing.assert_array_equal(rgba, swapped)

    def test_shape_mismatch_and_missing_cache_copy(self):
        pixels = _bgra(4, 4)
        other = _immutable(_bgra(5, 4))
        rgba = readonly_display_rgba(dict(pixels=pixels, rgbaPixels=other))
        self.assertIsNot(rgba, other)
        np.testing.assert_array_equal(rgba, pixels[:, :, [2, 1, 0, 3]])
        plain = readonly_display_rgba(dict(pixels=pixels))
        np.testing.assert_array_equal(plain, rgba)


if __name__ == "__main__":
    unittest.main()
