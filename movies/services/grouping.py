from collections import defaultdict

def index_by(items, key):
    """"Key → element" dictionary. key is a function: key(item) returns the key.
    Two elements with the same key → ValueError (silently overwriting one is a bug)."""
    index = {}
    for item in items:
        item_key = key(item)
        if item_key in index:
            raise ValueError(f"Duplicate key: {item_key!r}")
        index[item_key] = item
    return index


def group_by(items, key):
    """"Key → list of elements" dictionary, elements keep their original order."""
    groups = defaultdict(list)
    for item in items:
        groups[key(item)].append(item)
    return dict(groups)


def unique_in_order(values):
    """No repetitions; the first occurrence stays in place. O(n)."""
    seen = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def diff_ids(old_ids, new_ids):
    """(added, removed): what appeared and what disappeared, both lists in ascending order."""
    old_set = set(old_ids)
    new_set = set(new_ids)
    return sorted(new_set - old_set), sorted(old_set - new_set)


def top_by_average(pairs, n=3, min_count=1):
    """pairs – (title, rating) pairs. Titles with the highest average rating,
    at most n of them. Only titles with at least min_count ratings are considered.
    Ties on the average are sorted alphabetically."""
    scores = defaultdict(list)
    for title, score in pairs:
        scores[title].append(score)

    eligible = {title: values for title, values in scores.items() if len(values) >= min_count}
    ranked = sorted(
        eligible,
        key=lambda title: (-sum(eligible[title]) / len(eligible[title]), title),
    )
    return ranked[:n]