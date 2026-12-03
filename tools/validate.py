#!/usr/bin/env python3
"""Validate .xulvalley documents against board.schema.json.

    python3 tools/validate.py samples/*.xulvalley
    python3 tools/validate.py --strict path/to/My\\ Board.xulvalley

Beyond the schema, this checks the things a schema cannot express: that media
references resolve to files whose bytes hash to their own name, that ids
referenced by connectors and groups exist, that the items array is sorted by its
order keys, that the boards inside a board form a proper tree, and that a
quicklook/thumbnail.png, if there is one, is a real PNG. Every check that applies
to a board runs on the root and on every child board under `boards`.

The full JSON Schema check needs `pip install jsonschema`. Without it the
structural checks still run, and so does a check of every key the app cannot open
a document without.
"""
import argparse
import hashlib
import json
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = os.path.join(os.path.dirname(HERE), "board.schema.json")

# Keys each object may carry. The app ignores keys it doesn't know, so an unknown
# key is not an error — but it is almost always a typo, which --strict reports.
KNOWN = {
    "board": {"version", "items", "connectors", "background", "pattern", "patternColor",
              "viewport", "transition", "transitionSpeed", "slidePause", "autoplayLoop",
              "hudPosition",
              "styleDefaults", "groups", "boards"},
    "item": {"id", "frame", "rotation", "content", "groupID", "locked", "caption", "z"},
    "connector": {"id", "from", "to", "points", "color", "width", "routing", "dash",
                  "startArrow", "endArrow", "label", "labelPosition", "labelBackground", "above"},
}
# Keys the app cannot open a document without. Every other key has a default and may
# be left out. Kept here as well as in the schema so the check runs without jsonschema.
REQUIRED = {
    "board": ["items"],
    "item": ["id", "frame", "content"],
    "connector": ["id", "from", "to"],
    "group": ["id"],
    "viewport": ["center", "scale"],
}
# Required keys of each item kind's payload, for the kinds that have any.
REQUIRED_CONTENT = {
    "image": ["media", "naturalSize"],
    "video": ["media", "naturalSize"],
    "audio": ["media"],
    "pdf": ["media", "naturalSize", "pageCount"],
    "link": ["url"],
    "board": ["board"],
}
KINDS = {"text", "shape", "note", "image", "video", "audio", "pdf", "slide", "link", "table",
         "board"}
ROOT_ID = "00000000-0000-0000-0000-000000000000"
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
THUMBNAIL_MAX_SIDE = 512


def order_value(key):
    """Sort key for an OrderKey: shorter keys compare as if right-padded with 0."""
    return [ALPHABET.index(c) for c in key]


def bad_order_keys(keys):
    """The keys carrying characters outside base 62, which the app refuses to decode."""
    return [k for k in keys if any(c not in ALPHABET for c in k)]


def media_names(content):
    """Every media filename an item's content references."""
    for kind, payload in content.items():
        body = payload.get("_0", {})
        for field in ("media", "originalMedia", "imageMedia"):
            if isinstance(body, dict) and body.get(field):
                yield body[field]


def check_thumbnail(path):
    """Check quicklook/thumbnail.png: (problems, notes). The file is optional, and only
    a broken one is a problem. Its size and shape are what the app happens to write, so
    a tool's own preview outside them gets a note, not a failure."""
    thumbnail = os.path.join(path, "quicklook", "thumbnail.png")
    if not os.path.isfile(thumbnail):
        return [], []
    with open(thumbnail, "rb") as f:
        head = f.read(24)
    if len(head) < 24 or head[:8] != PNG_SIGNATURE or head[12:16] != b"IHDR":
        return ["quicklook/thumbnail.png is not a PNG"], []
    width, height = struct.unpack(">II", head[16:24])
    notes = []
    if max(width, height) > THUMBNAIL_MAX_SIDE:
        notes.append("quicklook/thumbnail.png is %dx%d; the app writes at most %d px on "
                     "the longer side" % (width, height, THUMBNAIL_MAX_SIDE))
    # One pixel of slack on the short side, for rounding.
    if max(width, height) > 2 * (min(width, height) + 1):
        notes.append("quicklook/thumbnail.png is %dx%d; the app keeps the ratio within "
                     "2:1" % (width, height))
    return [], notes


def cards(board):
    """(item id, child board id) for every board card on one board."""
    for it in board.get("items", []):
        content = it.get("content") if isinstance(it, dict) else None
        body = (content or {}).get("board", {}).get("_0") if isinstance(content, dict) else None
        if isinstance(body, dict) and body.get("board"):
            yield it.get("id"), body["board"]


def check_board(board, label, problems, strict):
    """The checks that apply to one board, root or child. Returns the media names its
    items reference, so the package can check media/ once for the whole document."""
    def where(text):
        return text if label == "board" else "%s: %s" % (label, text)

    def need(obj, keys, what):
        if not isinstance(obj, dict):
            problems.append(where("%s is not an object" % what))
            return
        for key in keys:
            if key not in obj:
                problems.append(where("%s has no %r — required, the app will not open this"
                                      % (what, key)))

    need(board, REQUIRED["board"], "board")
    if not isinstance(board, dict):
        return set()
    if "viewport" in board:
        need(board["viewport"], REQUIRED["viewport"], "viewport")
    for i, it in enumerate(board.get("items", [])):
        what = "item %s" % (it.get("id", "#%d" % i) if isinstance(it, dict) else "#%d" % i)
        need(it, REQUIRED["item"], what)
        content = it.get("content") if isinstance(it, dict) else None
        if isinstance(content, dict):
            for kind, payload in content.items():
                if kind in REQUIRED_CONTENT and isinstance(payload, dict):
                    need(payload.get("_0"), REQUIRED_CONTENT[kind], "%s (%s)" % (what, kind))
    for i, c in enumerate(board.get("connectors", [])):
        need(c, REQUIRED["connector"],
             "connector %s" % (c.get("id", "#%d" % i) if isinstance(c, dict) else "#%d" % i))
    for i, g in enumerate(board.get("groups", [])):
        need(g, REQUIRED["group"], "group #%d" % i)

    items = board.get("items", [])
    ids = {i.get("id") for i in items if isinstance(i, dict)}

    # Order keys: the array is kept sorted by them, and ties are not allowed.
    keyed = [i.get("z") for i in items if isinstance(i, dict) and i.get("z")]
    if keyed and len(keyed) != len(items):
        problems.append(where("some items carry a z key and some do not — write it on "
                              "every item or on none"))
    bad = bad_order_keys(keyed)
    for k in bad:
        problems.append(where("z key %r has characters outside 0-9A-Za-z" % k))
    if keyed and not bad:
        if len(set(keyed)) != len(keyed):
            problems.append(where("duplicate z keys: %s" % ", ".join(
                sorted({k for k in keyed if keyed.count(k) > 1}))))
        ordered = sorted(keyed, key=order_value)
        if ordered != keyed:
            problems.append(where("items are not in z order (paint order is the z key, and "
                                  "the array is kept sorted by it)"))

    referenced = set()
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("content"), dict):
            referenced.update(media_names(it["content"]))

    # Cross-references.
    groups = {g.get("id") for g in board.get("groups", []) if isinstance(g, dict)}
    for it in items:
        gid = it.get("groupID") if isinstance(it, dict) else None
        if gid and gid not in groups:
            problems.append(where("item %s is in group %s, which has no entry in groups"
                                  % (it.get("id"), gid)))
    for c in board.get("connectors", []):
        if not isinstance(c, dict):
            continue
        for end in ("from", "to"):
            att = (c.get(end) or {}).get("attached")
            if att and att.get("item") not in ids:
                problems.append(where("connector %s is attached to %s, which is not an item "
                                      "on this board" % (c.get("id"), att.get("item"))))
        if c.get("above") and c["above"] not in ids:
            problems.append(where("connector %s sits above %s, which is not an item on "
                                  "this board" % (c.get("id"), c["above"])))

    if strict:
        known = KNOWN["board"] if label == "board" else KNOWN["board"] - {"version", "boards"}
        for key in sorted(set(board) - known):
            problems.append(where("unknown board key %r (ignored by the app)" % key))
        for it in items:
            for key in sorted(set(it) - KNOWN["item"]):
                problems.append(where("unknown item key %r on %s" % (key, it.get("id"))))
            kinds = set(it.get("content", {}))
            for k in sorted(kinds - KINDS):
                problems.append(where("unknown item kind %r on %s" % (k, it.get("id"))))
        for c in board.get("connectors", []):
            for key in sorted(set(c) - KNOWN["connector"]):
                problems.append(where("unknown connector key %r on %s" % (key, c.get("id"))))

    return referenced


def check_tree(root, children, problems):
    """Boards inside boards: every card names a child board that exists, every child is
    named by exactly one card, and every child is reachable from the root. The app
    repairs a file that breaks these on open, so each one is a change it would make."""
    for key in children:
        if key.upper() == ROOT_ID:
            problems.append("boards has a key %s, which is reserved for the root; the app "
                            "refuses to open the file" % key)
    named = {}                                   # child id -> [(board label, card id)]
    for label, board in [("board", root)] + [("board %s" % k, b) for k, b in children.items()]:
        if not isinstance(board, dict):
            continue
        for card, target in cards(board):
            named.setdefault(target, []).append((label, card))
            if target not in children:
                problems.append("%s: card %s opens board %s, which is not in boards (the "
                                "app gives it a new empty board)" % (label, card, target))
    for target, refs in sorted(named.items()):
        if len(refs) > 1:
            problems.append("board %s is opened by %d cards (%s); each board has exactly "
                            "one, and the app re-points the others at new empty boards"
                            % (target, len(refs), ", ".join(c for _, c in refs)))
    # Walk down from the root; whatever the walk never reaches is dropped by the app.
    reached, queue = set(), [root]
    while queue:
        board = queue.pop()
        if not isinstance(board, dict):
            continue
        for _, target in cards(board):
            if target in children and target not in reached:
                reached.add(target)
                queue.append(children[target])
    for key in sorted(k for k in set(children) - reached if k.upper() != ROOT_ID):
        problems.append("board %s is in boards but no card reachable from the root opens "
                        "it (the app drops it, and everything below it)" % key)
    if any(isinstance(b, dict) and "boards" in b for b in children.values()):
        problems.append("a child board has its own boards key; the map is flat and only "
                        "the root's counts (the app ignores the rest)")


def check_package(path, strict=False, schema=None):
    problems = []
    board_path = os.path.join(path, "board.json")
    if not os.path.isfile(board_path):
        return ["no board.json — is this a .xulvalley package?"]
    with open(board_path) as f:
        try:
            board = json.load(f)
        except json.JSONDecodeError as e:
            return ["board.json is not valid JSON: %s" % e]

    if schema is not None:
        import jsonschema
        validator = jsonschema.Draft202012Validator(schema)
        for e in sorted(validator.iter_errors(board), key=lambda e: list(e.path)):
            where = "/".join(str(p) for p in e.path) or "(root)"
            problems.append("schema: %s: %s" % (where, e.message))

    children = board.get("boards", {}) if isinstance(board, dict) else {}
    if not isinstance(children, dict):
        problems.append("boards is not an object")
        children = {}

    # Every board, root first. Media is shared by the whole document.
    referenced = check_board(board, "board", problems, strict)
    for key, child in children.items():
        referenced |= check_board(child, "board %s" % key, problems, strict)

    if isinstance(board, dict):
        check_tree(board, children, problems)
        version = board.get("version", 1)
        has_cards = any(True for b in [board] + list(children.values())
                        if isinstance(b, dict) for _ in cards(b))
        if has_cards and isinstance(version, int) and version < 3:
            problems.append("the document has board cards but is stamped version %d; it "
                            "needs 3, or an older build fails to decode it instead of saying "
                            "it needs a newer version" % version)

    # Media: every reference resolves, every blob is referenced, every name is its hash.
    folder = os.path.join(path, "media")
    present = set(os.listdir(folder)) if os.path.isdir(folder) else set()
    present.discard(".DS_Store")
    for name in sorted(referenced - present):
        problems.append("media/%s is referenced but missing" % name)
    for name in sorted(present - referenced):
        problems.append("media/%s is not referenced by any item (dropped on next save)" % name)
    for name in sorted(referenced & present):
        digest = hashlib.sha256(open(os.path.join(folder, name), "rb").read()).hexdigest()
        if name.split(".")[0] != digest:
            problems.append("media/%s does not hash to its own name (expected %s)"
                            % (name, digest))

    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("packages", nargs="+", help="one or more .xulvalley documents")
    ap.add_argument("--strict", action="store_true",
                    help="also report keys the app would ignore (usually typos)")
    args = ap.parse_args()

    schema = None
    try:
        import jsonschema  # noqa: F401
        with open(SCHEMA) as f:
            schema = json.load(f)
    except ImportError:
        print("note: jsonschema is not installed — checking required keys and structure "
              "only, not value types (pip install jsonschema)\n", file=sys.stderr)

    failed = 0
    for path in args.packages:
        problems = check_package(path.rstrip("/"), strict=args.strict, schema=schema)
        thumbnail_problems, notes = check_thumbnail(path.rstrip("/"))
        problems += thumbnail_problems
        name = os.path.basename(path.rstrip("/"))
        if problems:
            failed += 1
            print("✗ %s" % name)
            for p in problems:
                print("    %s" % p)
        else:
            print("✓ %s" % name)
        for n in notes:
            print("    note: %s" % n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
