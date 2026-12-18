"""Recognise parked vehicles so they do not keep raising alerts or starting recordings.

A car parked in view is detected on every inference, and its box is never exactly the
same: YOLO jitters by a few pixels, a person walking past hides part of it, and a damaged
video frame can cut its box in half. Compared frame to frame, any of these looks like
movement, so a parked car used to raise an alert after every cooldown and start a new
clip again and again.

This module remembers where vehicles have stopped. A vehicle becomes *parked* once its
box stays in nearly the same place (:data:`CANDIDATE_MIN_IOU`) for
:data:`STATIONARY_SECONDS`, over at least :data:`MIN_OBSERVATIONS` inferences. Those
need not be consecutive: inference only runs while something moves, so a parked car
seen once now and again a minute later, in the same spot, is parked.

After that, any vehicle box that roughly matches the parked position is dropped before
alerting and recording. "Roughly" is deliberately loose (see :func:`matches_parked`), so
jitter, partial occlusion, and damaged frames all still count as the same parked car.
Once the car drives off, its boxes stop matching, it is treated as moving again, and
the parked position is forgotten after it has been missing for a while.

The vehicle's arrival is not affected: it moves while it drives in, which raises the
one alert and records the clip as before.
"""

import logging
from dataclasses import dataclass

from surveillance.detection import Detection

LOGGER = logging.getLogger(__name__)

# A vehicle must stay this long, in nearly the same place, before it counts as parked.
STATIONARY_SECONDS = 10.0
MIN_OBSERVATIONS = 3
# How closely boxes must agree while a vehicle is being confirmed as stationary. Tighter
# than the parked match below, so a car creeping into a space is still treated as moving.
CANDIDATE_MIN_IOU = 0.7
# Tolerance for recognising an already-parked vehicle (the jitter buffer).
PARKED_MIN_IOU = 0.5
# A partial box (occluded or damaged frame) still matches when it lies mostly inside
# the parked position and is not a tiny piece of it.
PARKED_MIN_CONTAINMENT = 0.85
PARKED_MIN_AREA_FRACTION = 0.4
# Forget a parked vehicle once inference has run for this long without seeing it, and
# it has been missed this many times (detections flicker, especially at night).
PARKED_FORGET_SECONDS = 30.0
PARKED_FORGET_MISSES = 10
# A candidate that was not seen by this many inferences in a row has moved on.
CANDIDATE_FORGET_MISSES = 2

Box = tuple[float, float, float, float]


def _area(box: Box) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _intersection(a: Box, b: Box) -> float:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    return max(0.0, width) * max(0.0, height)


def iou(a: Box, b: Box) -> float:
    overlap = _intersection(a, b)
    union = _area(a) + _area(b) - overlap
    return overlap / union if union > 0 else 0.0


def matches_parked(box: Box, parked: Box) -> bool:
    """Whether ``box`` is the parked vehicle at ``parked``, allowing for jitter and occlusion."""
    if iou(box, parked) >= PARKED_MIN_IOU:
        return True
    area, parked_area = _area(box), _area(parked)
    if area <= 0 or parked_area <= 0:
        return False
    return (
        _intersection(box, parked) / area >= PARKED_MIN_CONTAINMENT
        and area / parked_area >= PARKED_MIN_AREA_FRACTION
    )


@dataclass
class _Candidate:
    # Where it was first seen. Later boxes are compared with this one, not the latest, so a
    # car creeping forward drifts out of the match instead of being dragged along with it.
    box: Box
    first_seen: float
    last_seen: float
    observations: int = 1
    misses: int = 0


@dataclass
class _Parked:
    box: Box
    last_seen: float
    misses: int = 0


class StationaryVehicles:
    """One camera's memory of parked vehicles. Call :meth:`filter` once per inference."""

    def __init__(self, camera_id: str = "") -> None:
        self.camera_id = camera_id
        self._candidates: list[_Candidate] = []
        self._parked: list[_Parked] = []

    @property
    def parked_count(self) -> int:
        return len(self._parked)

    def reset(self) -> None:
        """Forget everything, for example after the camera's image geometry changed."""
        self._candidates.clear()
        self._parked.clear()

    def filter(self, detections: list[Detection], now: float) -> list[Detection]:
        """Return ``detections`` without the parked vehicles, and learn from this inference."""
        kept: list[Detection] = []
        matched_parked: set[int] = set()
        matched_candidates: set[int] = set()
        for detection in detections:
            if detection.category != "vehicle":
                kept.append(detection)
                continue
            box = tuple(float(value) for value in detection.box)
            parked_index = self._best_parked(box, matched_parked)
            if parked_index is not None:
                matched_parked.add(parked_index)
                parked = self._parked[parked_index]
                parked.last_seen, parked.misses = now, 0
                continue
            kept.append(detection)
            self._observe_candidate(box, now, matched_candidates)
        self._age(now, matched_parked, matched_candidates)
        # Promote after aging, so a candidate is never both promoted and dropped here.
        promoted = [
            candidate for candidate in self._candidates
            if candidate.observations >= MIN_OBSERVATIONS
            and candidate.last_seen - candidate.first_seen >= STATIONARY_SECONDS
        ]
        for candidate in promoted:
            self._candidates.remove(candidate)
            self._parked.append(_Parked(candidate.box, candidate.last_seen))
            LOGGER.info(
                "Vehicle is parked; ignoring it for alerts and recording camera_id=%s box=%s",
                self.camera_id, tuple(round(value) for value in candidate.box),
            )
        return kept

    def _best_parked(self, box: Box, taken: set[int]) -> int | None:
        best, best_iou = None, -1.0
        for index, parked in enumerate(self._parked):
            if index in taken or not matches_parked(box, parked.box):
                continue
            overlap = iou(box, parked.box)
            if overlap > best_iou:
                best, best_iou = index, overlap
        return best

    def _observe_candidate(self, box: Box, now: float, taken: set[int]) -> None:
        best, best_iou = None, CANDIDATE_MIN_IOU
        for index, candidate in enumerate(self._candidates):
            if index in taken:
                continue
            overlap = iou(box, candidate.box)
            if overlap >= best_iou:
                best, best_iou = index, overlap
        if best is None:
            self._candidates.append(_Candidate(box, now, now))
            taken.add(len(self._candidates) - 1)
            return
        candidate = self._candidates[best]
        candidate.last_seen = now
        candidate.observations += 1
        candidate.misses = 0
        taken.add(best)

    def _age(self, now: float, matched_parked: set[int], matched_candidates: set[int]) -> None:
        for index, candidate in enumerate(self._candidates):
            if index not in matched_candidates:
                candidate.misses += 1
        self._candidates = [
            candidate for candidate in self._candidates
            if candidate.misses < CANDIDATE_FORGET_MISSES
        ]
        remaining = []
        for index, parked in enumerate(self._parked):
            if index not in matched_parked:
                parked.misses += 1
            if (
                parked.misses >= PARKED_FORGET_MISSES
                and now - parked.last_seen >= PARKED_FORGET_SECONDS
            ):
                LOGGER.info(
                    "Parked vehicle is gone camera_id=%s box=%s",
                    self.camera_id, tuple(round(value) for value in parked.box),
                )
                continue
            remaining.append(parked)
        self._parked = remaining
