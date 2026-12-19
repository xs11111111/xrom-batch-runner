"""Match the service's reference glyphs to its click-verification image."""
from __future__ import annotations

import base64
import io

import cv2
import numpy as np
from PIL import Image


class UnsupportedChallenge(RuntimeError):
    pass


def _decode(value: str) -> np.ndarray:
    data = base64.b64decode(value.split(',', 1)[-1])
    return np.array(Image.open(io.BytesIO(data)).convert('RGBA'))


def _reference_regions(piece: np.ndarray, count: int) -> list[np.ndarray]:
    hsv = cv2.cvtColor(piece[:, :, :3], cv2.COLOR_RGB2HSV)
    valid = (hsv[:, :, 1] > 70) & (piece[:, :, 3] > 120)
    histogram = np.bincount((hsv[:, :, 0][valid] // 5).astype(int), minlength=36)
    height = piece.shape[0]
    regions = []
    for group in np.argsort(histogram)[::-1][:12]:
        if not histogram[group]:
            continue
        distance = np.abs(hsv[:, :, 0].astype(int) - (int(group) * 5 + 2))
        distance = np.minimum(distance, 180 - distance)
        mask = ((distance < 10) & valid).astype('uint8') * 255
        _, _, boxes, _ = cv2.connectedComponentsWithStats(cv2.dilate(mask, np.ones((3, 3), np.uint8)), 8)
        for x, y, width, box_height, area in boxes[1:]:
            if not (height * .3 <= width <= height * 1.2 and height * .45 <= box_height <= height and area >= 80):
                continue
            center = float(x + width / 2)
            if any(abs(center - old[0]) < height * .2 for old in regions):
                continue
            crop = mask[y:y + box_height, x:x + width]
            regions.append((center, int(np.count_nonzero(crop)), crop))
    if len(regions) < count:
        raise UnsupportedChallenge('Reference glyphs could not be separated confidently')
    regions = sorted(sorted(regions, key=lambda item: item[1], reverse=True)[:count], key=lambda item: item[0])
    return [item[2] for item in regions]


def solve_click_challenge(detail: dict) -> list[int]:
    if detail.get('kind') == 'drag':
        image = _decode(detail['image'])
        piece = _decode(detail['piece'])
        alpha = (piece[:, :, 3] > 240).astype('uint8')
        inner = cv2.erode(alpha, np.ones((3, 3), np.uint8))
        border = alpha - inner
        gray = cv2.cvtColor(image[:, :, :3], cv2.COLOR_RGB2GRAY).astype(np.float32)
        edges = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))
        edge_score = cv2.matchTemplate(edges, border.astype(np.float32), cv2.TM_CCORR) / max(1, border.sum())
        inside_score = cv2.matchTemplate(gray, inner.astype(np.float32), cv2.TM_CCORR) / max(1, inner.sum())
        score = edge_score - .6 * inside_score
        _, confidence, _, point = cv2.minMaxLoc(score)
        if confidence < 20:
            raise UnsupportedChallenge('Drop-position match confidence is insufficient')
        return [int(point[0]), int(point[1])]
    if detail.get('kind') != 'text':
        raise UnsupportedChallenge('Unsupported click-verification kind: ' + str(detail.get('kind')))
    count = int(detail.get('count', 0))
    if not 1 <= count <= 4:
        raise UnsupportedChallenge('Unexpected reference count')
    image = _decode(detail['image'])
    piece = _decode(detail['piece'])
    templates = _reference_regions(piece, count)
    dark = (image[:, :, :3].max(axis=2) < 90).astype('uint8') * 255
    background = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    selected = []
    for template in templates:
        best = (-1.0, None)
        for dilation in (0, 1, 2):
            expanded = cv2.dilate(template, np.ones((dilation + 1, dilation + 1), np.uint8))
            for scale in np.arange(.75, 1.56, .05):
                resized = cv2.resize(expanded, None, fx=float(scale), fy=float(scale))
                for angle in range(-24, 25, 4):
                    height, width = resized.shape
                    transform = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1)
                    rotated_width = int(abs(transform[0, 0]) * width + abs(transform[0, 1]) * height) + 2
                    rotated_height = int(abs(transform[0, 1]) * width + abs(transform[0, 0]) * height) + 2
                    transform[0, 2] += (rotated_width - width) / 2
                    transform[1, 2] += (rotated_height - height) / 2
                    rotated = cv2.warpAffine(resized, transform, (rotated_width, rotated_height))
                    if rotated_width > background.shape[1] or rotated_height > background.shape[0]:
                        continue
                    scores = cv2.matchTemplate(background, rotated, cv2.TM_CCOEFF_NORMED)
                    for old_x, old_y in selected:
                        cx, cy = int(old_x - rotated_width / 2), int(old_y - rotated_height / 2)
                        scores[max(0, cy - 18):cy + 19, max(0, cx - 18):cx + 19] = -1
                    _, score, _, point = cv2.minMaxLoc(scores)
                    if score > best[0]:
                        best = (score, (round(point[0] + rotated_width / 2), round(point[1] + rotated_height / 2)))
        if best[0] < .62 or best[1] is None:
            raise UnsupportedChallenge('Glyph match confidence is insufficient')
        selected.append(best[1])
    return [coordinate for point in selected for coordinate in point]
