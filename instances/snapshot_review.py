"""How a VM's snapshots descend from each other, and which are worth a look for removal."""


def snapshot_tree(snapshots, keep):
    """Render a forest including missing parents and cycles, without recursion."""
    names = {s["name"] for s in snapshots}
    children = {}
    for snap in snapshots:
        parent = snap.get("parent")
        children.setdefault(parent if parent in names else "", []).append(snap)
    internal = [s for s in snapshots if not s.get("external")]
    protected = {s["name"] for s in internal[:keep]}
    seen, rows = set(), []
    for root in children.get("", []) + snapshots:
        stack = [(root, 0)]
        while stack:
            snap, depth = stack.pop()
            name = snap["name"]
            if name in seen:
                continue
            seen.add(name)
            review = (keep > 0 and name not in protected and not snap.get("current")
                      and not snap.get("children") and not snap.get("external"))
            rows.append((snap, "│  " * min(10, depth) + ("└─ " if depth else ""), review))
            stack.extend((child, depth + 1) for child in reversed(children.get(name, [])))
    return rows


def note_review(snapshots, keep):
    """Marks the snapshots, the newest first, for their list: the one it was taken after when that is not the
    next in the list (branch), and whether snapshot_tree finds it worth a look for removal."""
    names = [snap["name"] for snap in snapshots]
    for index, snap in enumerate(snapshots):
        parent = snap.get("parent")
        snap["branch"] = parent if parent in names and names[index + 1:index + 2] != [parent] else ""
    for snap, _line, review in snapshot_tree(snapshots, keep):
        snap["review"] = review
