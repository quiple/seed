"""Make closed Glyphs contours interpolate by subdividing existing segments."""

from dataclasses import dataclass
from math import fsum, isclose, sqrt

from fontTools.pens.areaPen import AreaPen
from fontTools.pens.pointInsidePen import PointInsidePen
from fontTools.pens.recordingPen import RecordingPen
from glyphsLib.filters.eraseOpenCorners import EraseOpenCornersPen


def point(node):
    return complex(node[0], node[1])


def evaluate(points, t):
    while len(points) > 1:
        points = tuple(a + (b - a) * t for a, b in zip(points, points[1:]))
    return points[0]


def split(points, t):
    levels = [points]
    while len(levels[-1]) > 1:
        last = levels[-1]
        levels.append(tuple(a + (b - a) * t for a, b in zip(last, last[1:])))
    return tuple(level[0] for level in levels), tuple(level[-1] for level in reversed(levels))


def cubic(segment):
    if len(segment) == 4:
        return segment
    start, end = segment
    delta = (end - start) / 3
    return start, start + delta, end - delta, end


def draw(segments, pen):
    def xy(z):
        return z.real, z.imag

    pen.moveTo(xy(segments[0][0]))
    for segment in segments:
        if len(segment) == 4:
            pen.curveTo(*(xy(z) for z in segment[1:]))
        else:
            pen.lineTo(xy(segment[-1]))
    pen.closePath()


def area(segments):
    pen = AreaPen()
    draw(segments, pen)
    return pen.value


def length(segment):
    if len(segment) == 2:
        return abs(segment[1] - segment[0])
    samples = [evaluate(segment, t) for t in (0, 0.25, 0.5, 0.75, 1)]
    return fsum(abs(b - a) for a, b in zip(samples, samples[1:]))


def squared(z):
    return z.real * z.real + z.imag * z.imag


def tangent(segment):
    start = segment[0]
    for end in segment[1:]:
        delta = end - start
        if delta:
            return delta / abs(delta)
    return 0j


@dataclass
class Contour:
    segments: list
    smooth: list

    @classmethod
    def read(cls, shape):
        if not shape.get("closed") or shape.keys() != {"closed", "nodes"}:
            raise ValueError("expected a closed path containing line and cubic nodes")
        nodes = shape["nodes"]
        if any(len(node) != 3 or node[2] not in {"l", "ls", "o", "c", "cs"} for node in nodes):
            raise ValueError("unsupported outline node")
        start = next(i for i, node in enumerate(nodes) if node[2] != "o")
        nodes = nodes[start:] + nodes[:start]
        segments, smooth, controls = [], [], []
        previous = point(nodes[0])
        for node in nodes[1:] + nodes[:1]:
            here = point(node)
            kind = node[2]
            if kind == "o":
                controls.append(here)
                continue
            if len(controls) != (2 if kind.startswith("c") else 0):
                raise ValueError("outline segment has an unexpected number of controls")
            segments.append((previous, *controls, here))
            smooth.append(kind.endswith("s"))
            previous, controls = here, []
        return cls(segments, smooth)

    def __post_init__(self):
        self.lengths = [length(segment) for segment in self.segments]
        self.signed_area = area(self.segments)
        points = [z for segment in self.segments for z in segment]
        self.width = max(z.real for z in points) - min(z.real for z in points)
        self.height = max(z.imag for z in points) - min(z.imag for z in points)
        self.center = complex(
            min(z.real for z in points) + self.width / 2,
            min(z.imag for z in points) + self.height / 2,
        )
        self.scale = max(self.width, self.height, 1)
        self.anchors = [
            ((segment[0] - self.center) / self.scale,
             -tangent(self.segments[index - 1][::-1]), tangent(segment))
            for index, segment in enumerate(self.segments)
        ]

    @property
    def winding(self):
        if abs(self.signed_area) < 1e-8:
            return 0
        return 1 if self.signed_area > 0 else -1

    def match_cost(self, other):
        return (
            squared(self.center - other.center)
            + 0.2 * ((self.width - other.width) ** 2 + (self.height - other.height) ** 2)
            + 0.3 * (sqrt(abs(self.signed_area)) - sqrt(abs(other.signed_area))) ** 2
        )


def assign_contours(reference, contours):
    """Pair nearby same-winding contours, leaving extra slots empty."""
    pairs = sorted(
        (target.match_cost(contour), slot, index)
        for slot, target in enumerate(reference)
        for index, contour in enumerate(contours)
    )
    assigned, used = {}, set()
    for _, slot, index in pairs:
        if slot not in assigned and index not in used:
            assigned[slot] = contours[index]
            used.add(index)
            if len(used) == len(contours):
                break
    return [assigned.get(slot) for slot in range(len(reference))]


def point_on_seam_inside(contour, start, end):
    for fraction in (0.25, 0.5, 0.75):
        point = start + fraction * (end - start)
        pen = PointInsidePen(None, (point.real, point.imag))
        draw(contour.segments, pen)
        if not pen.getResult():
            return False
    return True


def cut_contour(contour, i, j):
    first = contour.segments[i][0]
    second = contour.segments[j][0]
    left = Contour(
        contour.segments[i:j] + [(second, first)],
        contour.smooth[i:j - 1] + [False, False],
    )
    right = Contour(
        contour.segments[j:] + contour.segments[:i] + [(first, second)],
        (contour.smooth[j:] + contour.smooth[:i])[:-1] + [False, False],
    )
    # Each original segment occurs in one part and the cut line runs in both
    # directions. Its contribution to the original winding is exactly zero.
    if not isclose(left.signed_area + right.signed_area, contour.signed_area, abs_tol=1e-6, rel_tol=1e-10):
        raise ValueError("separating joined contours changed the outline area")
    return left, right


def joined_stroke_parts(contour, a, b):
    """Find a short internal cut connecting two corners of a joined outline."""
    center = b.center - contour.center
    if abs(center.real) > contour.width / 2 + 25 or abs(center.imag) > contour.height / 2 + 25:
        return None
    original_size = abs(contour.signed_area)
    reference_size = abs(a.signed_area) + abs(b.signed_area)
    if original_size < 0.6 * reference_size:
        return None
    corners = [
        index for index, (_, incoming, outgoing) in enumerate(contour.anchors)
        if incoming and outgoing and squared(incoming - outgoing) > 0.2
    ]
    max_cut = min(175, 0.27 * contour.scale)
    limit = 0.8 * (contour.match_cost(a) + contour.match_cost(b))
    best = None
    for n, i in enumerate(corners):
        start = contour.segments[i][0]
        for j in corners[n + 1:]:
            end = contour.segments[j][0]
            if min(j - i, len(contour.segments) - j + i) < 3 or not 4 <= abs(end - start) <= max_cut:
                continue
            left, right = cut_contour(contour, i, j)
            if left.winding != contour.winding or right.winding != contour.winding:
                continue
            if min(abs(left.signed_area), abs(right.signed_area)) < 0.08 * original_size:
                continue
            direct = left.match_cost(a) + right.match_cost(b)
            reverse = right.match_cost(a) + left.match_cost(b)
            score = min(direct, reverse) + 0.1 * squared(end - start)
            if score < limit and point_on_seam_inside(contour, start, end):
                limit = score
                best = (score, (left, right) if direct <= reverse else (right, left))
    return best


def complete_joined_contours(reference, contours):
    assigned = assign_contours(reference, contours)
    if len(reference) == len(contours) or not contours or reference[0].winding == 0:
        return assigned
    for index, current in enumerate(assigned):
        if current is not None:
            continue
        candidates = []
        for other, joined in enumerate(assigned):
            if joined is None:
                continue
            parts = joined_stroke_parts(joined, reference[other], reference[index])
            if parts is not None:
                score, pair = parts
                candidates.append((score, other, pair))
        if candidates:
            _, other, (first, second) = min(candidates, key=lambda result: result[:2])
            assigned[other], assigned[index] = first, second
    return assigned


def fractions(lengths):
    # A zero-length segment still occupies a distinct position in the sequence.
    total = max(fsum(lengths), 1)
    step = total * 1e-10
    result = [0.0]
    for value in lengths:
        result.append(result[-1] + max(value, step))
    return [position / result[-1] for position in result]


def anchor_cost(a, b):
    position, incoming, outgoing = (squared(x - y) for x, y in zip(a, b))
    return position + 0.10 * (incoming + outgoing)


def slot_mapping(target_breaks, source_lengths, costs):
    """Align existing on-curves in order to a denser reference contour."""
    source_count, target_count = len(costs), len(target_breaks) - 1
    if target_count == source_count:
        return fsum(row[i] for i, row in enumerate(costs)), list(range(source_count + 1))
    source_breaks = fractions(source_lengths)

    # For each source point, choose a later target slot. Carry the best predecessor
    # forward as slots increase so the alignment is linear in the search grid.
    spare = target_count - source_count
    scores, predecessors = {0: costs[0][0]}, []
    for index in range(1, source_count):
        choices, previous = {}, {}
        best_slot, best_cost = 0, float("inf")
        for slot in range(index, index + spare + 1):
            if scores.get(slot - 1, float("inf")) < best_cost:
                best_slot, best_cost = slot - 1, scores[slot - 1]
            arc_delta = target_breaks[slot] - source_breaks[index]
            choices[slot] = best_cost + costs[index][slot] + 0.25 * arc_delta**2
            previous[slot] = best_slot
        predecessors.append(previous)
        scores = choices

    slot = min(scores, key=scores.get)
    score = scores[slot]
    indices = [target_count, slot]
    for previous in reversed(predecessors):
        slot = previous[slot]
        indices.append(slot)
    return score, list(reversed(indices))


def align_points(reference, contour, ref_breaks):
    costs = [[anchor_cost(source, target) for target in reference.anchors]
             for source in contour.anchors]
    # Check the most plausible cyclic starts using the whole contour, rather
    # than matching the start by position alone.
    starts = sorted(range(len(costs)), key=lambda index: costs[index][0])[:6]
    candidates = []
    for start in starts:
        score, mapping = slot_mapping(
            ref_breaks,
            contour.lengths[start:] + contour.lengths[:start],
            costs[start:] + costs[:start],
        )
        candidates.append((score, start, mapping))
    _, start, mapping = min(candidates)
    return start, mapping


def subdivide(segment, cuts):
    previous = 0.0
    remaining = segment
    for end in [*cuts, 1.0]:
        if end == 1:
            part = remaining
        else:
            part, remaining = split(remaining, (end - previous) / (1 - previous))

        # Agreement at four parameters establishes that the two cubics describe
        # the same polynomial on this interval, including straight segments.
        for t in (0, 1 / 3, 2 / 3, 1):
            expected = evaluate(segment, previous + (end - previous) * t)
            if abs(evaluate(part, t) - expected) > 1e-8:
                raise ValueError("subdivision changed the shape of a segment")
        yield part
        previous = end


def align(reference, contour):
    if contour is reference:
        return contour.segments, contour.smooth

    ref_breaks = fractions(reference.lengths)
    start, mapping = align_points(reference, contour, ref_breaks)
    segments = contour.segments[start:] + contour.segments[:start]
    smooth = contour.smooth[start:] + contour.smooth[:start]
    parts, flags = [], []
    for index, (segment, a, b) in enumerate(zip(segments, mapping, mapping[1:])):
        if b == a + 1:
            parts.append(segment)
        else:
            span = ref_breaks[b] - ref_breaks[a]
            cuts = [(ref_breaks[i] - ref_breaks[a]) / span for i in range(a + 1, b)]
            parts.extend(subdivide(segment, cuts))
        flags.extend([True] * (b - a - 1) + [smooth[index]])
    return parts, flags


def collapse_point(reference, contours):
    # Place an absent contour near existing strokes so it emerges near the
    # matching feature as the weight changes. All its points coincide.
    if not contours:
        return reference.center
    return min(
        (segment[0] for contour in contours for segment in contour.segments),
        key=lambda z: squared(z - reference.center),
    )


def glyphs_nodes(segments, smooth):
    def coordinates(z):
        return [round(z.real, 10), round(z.imag, 10)]

    nodes = []
    for segment, is_smooth in zip(segments, smooth):
        nodes.extend(coordinates(z) + ["o"] for z in segment[1:-1])
        end = segment[-1]
        kind = "c" if len(segment) == 4 else "l"
        nodes.append(coordinates(end) + [kind + ("s" if is_smooth else "")])
    return nodes


def reverses_between(left, right, left_path, right_path):
    if left.winding == 0:
        return False
    segments = [
        tuple((a + b) / 2 for a, b in zip(cubic(first), cubic(second)))
        for first, second in zip(left_path, right_path)
    ]
    start, end = abs(left.signed_area), abs(right.signed_area)
    midpoint = left.winding * area(segments)
    # Winding area is quadratic in the interpolated coordinates. Check the
    # lowest area anywhere between these two masters.
    a = 2 * (start + end - 2 * midpoint)
    b = end - start - a
    if a <= 0:
        return False
    minimum = -b / (2 * a)
    return 0 < minimum < 1 and start + (a * minimum + b) * minimum < -1e-6


def compiler_would_trim(segments):
    if not any(len(segment) == 2 for segment in segments):
        return False
    # Run the same open-corner detection as glyphsLib. A line near an internal
    # seam can resemble an open corner even though both curves must be preserved.
    pen = EraseOpenCornersPen(RecordingPen())
    rounded = [
        tuple(complex(round(z.real, 10), round(z.imag, 10)) for z in segment)
        for segment in segments
    ]
    draw(rounded[1:] + rounded[:1], pen)
    return pen.affected


def match_slot(contours, master_contours, weight_order):
    real = [contour for contour in contours if contour is not None]
    reference = max(real, key=lambda contour: len(contour.segments))
    aligned = {index: align(reference, contour) for index, contour in enumerate(contours) if contour is not None}
    for cut, (left, right) in enumerate(zip(weight_order, weight_order[1:]), 1):
        if left in aligned and right in aligned and reverses_between(
            contours[left], contours[right], aligned[left][0], aligned[right][0]
        ):
            # A one-to-one morph would invert this filled contour. Use two
            # slots with coincident points on the opposite side instead.
            for indices in (weight_order[:cut], weight_order[cut:]):
                part = [contour if i in indices else None for i, contour in enumerate(contours)]
                yield from match_slot(part, master_contours, weight_order)
            return

    segment_types = [any(len(segment) == 4 for segment in slot) for slot in zip(*(a[0] for a in aligned.values()))]
    common_smooth = [all(slot) for slot in zip(*(a[1] for a in aligned.values()))]
    paths = []
    for index, (contour, layer) in enumerate(zip(contours, master_contours)):
        if contour is None:
            at = collapse_point(reference, layer)
            segments = [(at, at)] * len(segment_types)
        else:
            segments, _ = aligned[index]
        segments = [cubic(s) if is_curve else s for s, is_curve in zip(segments, segment_types)]
        original_area = 0 if contour is None else contour.signed_area
        if not isclose(area(segments), original_area, abs_tol=1e-6, rel_tol=1e-10):
            raise ValueError("outline winding area changed")
        paths.append(segments)

    if any(compiler_would_trim(path) for path in paths):
        paths = [[cubic(segment) for segment in path] for path in paths]
    yield [{"closed": 1, "nodes": glyphs_nodes(path, common_smooth)} for path in paths]


def compatible_shapes(masters, weight_order):
    """Return corresponding paths in every master with the same node topology."""
    if all(shapes == masters[0] for shapes in masters):
        return masters
    layers = [[Contour.read(shape) for shape in shapes] for shapes in masters]
    output = [[] for _ in layers]
    for winding in (-1, 1, 0):
        groups = [[contour for contour in layer if contour.winding == winding] for layer in layers]
        reference = max(groups, key=len)
        aligned = [
            reference if group is reference else complete_joined_contours(reference, group)
            for group in groups
        ]
        for slot in zip(*aligned):
            for shapes in match_slot(slot, layers, weight_order):
                for shape, destination in zip(shapes, output):
                    destination.append(shape)
    return output


def outline_signature(shapes):
    return tuple((shape["closed"], tuple(node[2] for node in shape["nodes"])) for shape in shapes)
