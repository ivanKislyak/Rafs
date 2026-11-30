def index_by(items, key):
    """“Key → element” dictionary. key – function: key(item) returns a key.
    Two elements with the same key → ValueError (overwriting them by default is a bug)"""
    # TODO


def group_by(items, key):
    """“Key → list of elements” dictionary in its original order"""
    # TODO


def unique_in_order(values):
    """No repetitions; the first occurrence remains in place. O(n)."""
    # TODO


def diff_ids(old_ids, new_ids):
    """(added, removed): What appeared and what disappeared; both lists are in ascending order"""
    # TODO


def top_by_average(pairs, n=3, min_count=1):
    """pairs – pairs (title, rating). The titles with the highest average rating,
    no more than n in number. Only titles with at least min_count ratings are considered.
    If the average ratings are tied, they are sorted alphabetically"""
    # TODO