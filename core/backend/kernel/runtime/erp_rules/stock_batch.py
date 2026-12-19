"""Trace a batch through submitted repacks without conflating similar labels."""

from collections import defaultdict


def batch_label(number, item_code=None):
    number = str(number or "")
    prefix, separator, label = number.partition(":")
    return label if separator and (prefix == item_code or (item_code is None and prefix.startswith("BOS-INV-"))) else number


def repack_edges(rows, sources):
    sides = defaultdict(lambda: defaultdict(set))
    for row in rows:
        if batch := row["batch_no"]:
            label = batch_label(batch, row["item_code"]).upper()
            sides[row["voucher_no"], label.partition("@")[0]][row["type_of_transaction"]].add((batch, label))
    edges = defaultdict(set)
    for (voucher, _), side in sides.items():
        for source, label in side["Outward"]:
            if source not in sources:
                continue
            targets = {batch for batch, other in side["Inward"] if other == label or "@" not in label or "@" not in other}
            if targets - {source}:
                if len(side["Outward"]) > 1 and any("@" not in other for _, other in side["Inward"]):
                    edges[source].add((None, voucher))
                edges[source].update((target, voucher) for target in targets)
    return edges


def repack_paths(starts, edges):
    paths = {}
    for start in starts:
        batch, seen, path = start, {start}, []
        while successors := edges.get(batch):
            if len(successors) != 1:
                path = None
                break
            target, voucher = next(iter(successors))
            if not target or target in seen:
                path = None
                break
            path.append([batch, target, voucher])
            seen.add(target)
            batch = target
        paths[start] = path
    return paths
