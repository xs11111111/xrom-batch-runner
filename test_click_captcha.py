import base64
import io
import unittest

from PIL import Image, ImageDraw, ImageFont

from click_captcha import UnsupportedChallenge, solve_click_challenge


def encode(image):
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    return base64.b64encode(stream.getvalue()).decode()


class ClickChallengeTests(unittest.TestCase):
    def test_drag_finds_both_coordinates(self):
        piece = Image.new('RGBA', (64, 64))
        draw = ImageDraw.Draw(piece)
        draw.rounded_rectangle((10, 10, 52, 52), radius=5, fill=(120, 180, 200, 255))
        draw.ellipse((3, 23, 20, 39), fill=(120, 180, 200, 255))
        image = Image.new('RGB', (300, 220), (150, 190, 220))
        image.paste((25, 45, 55), (110, 120, 174, 184), piece.getchannel('A'))
        points = solve_click_challenge({'kind': 'drag', 'image': encode(image), 'piece': encode(piece)})
        self.assertLessEqual(abs(points[0] - 110), 1)
        self.assertLessEqual(abs(points[1] - 120), 1)

    def test_reference_order_and_image_coordinates(self):
        font = ImageFont.load_default(size=28)
        piece = Image.new('RGBA', (150, 40))
        draw = ImageDraw.Draw(piece)
        draw.text((10, 2), 'A', font=font, fill=(130, 10, 150))
        draw.text((90, 2), 'B', font=font, fill=(110, 95, 5))
        draw.line((40, 22, 75, 22), fill=(145, 0, 0), width=1)
        image = Image.new('RGB', (300, 220), (210, 220, 235))
        draw = ImageDraw.Draw(image)
        expected = []
        for letter, point in [('B', (220, 145)), ('C', (150, 60)), ('A', (55, 95))]:
            draw.text(point, letter, font=font, fill='black', stroke_width=1, stroke_fill='white')
            box = draw.textbbox(point, letter, font=font)
            if letter != 'C':
                expected.append((letter, ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)))
        points = solve_click_challenge({'kind': 'text', 'count': 2, 'image': encode(image), 'piece': encode(piece)})
        expected = dict(expected)
        for index, letter in enumerate(('A', 'B')):
            self.assertLess(abs(points[index * 2] - expected[letter][0]), 8)
            self.assertLess(abs(points[index * 2 + 1] - expected[letter][1]), 8)

    def test_blank_or_unsupported_challenges_stop(self):
        with self.assertRaises(UnsupportedChallenge):
            solve_click_challenge({'kind': 'unknown', 'count': 2})
        blank = encode(Image.new('RGBA', (150, 40)))
        with self.assertRaises(UnsupportedChallenge):
            solve_click_challenge({'kind': 'text', 'count': 2, 'image': blank, 'piece': blank})


if __name__ == '__main__':
    unittest.main()
