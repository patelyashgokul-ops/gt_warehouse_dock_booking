"""Half-open UTC interval algebra; no ORM or rounding in duration calculations."""


def merge(intervals):
    result = []
    for left, right in sorted((a, b) for a, b in intervals if a < b):
        if result and left <= result[-1][1]:
            result[-1] = (result[-1][0], max(right, result[-1][1]))
        else:
            result.append((left, right))
    return result


def intersect(left, right):
    left, right = merge(left), merge(right)
    result, i, j = [], 0, 0
    while i < len(left) and j < len(right):
        a, b = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if a < b:
            result.append((a, b))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return result


def subtract(intervals, exclusions):
    result = merge(intervals)
    for a, b in merge(exclusions):
        pieces = []
        for left, right in result:
            if b <= left or a >= right:
                pieces.append((left, right))
            else:
                if left < a:
                    pieces.append((left, a))
                if b < right:
                    pieces.append((b, right))
        result = pieces
    return result


def minutes(intervals):
    return sum((b - a).total_seconds() / 60 for a, b in merge(intervals))


def ratio(numerator, denominator):
    return numerator / denominator * 100 if denominator else None
