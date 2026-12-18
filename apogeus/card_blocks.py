"""Compact presentation blocks for model-authored cards and their text-only clients."""


class InvalidCard(ValueError):
    pass


def check(ok, reason="Invalid card value or incompatible fields"):
    if not ok:
        raise InvalidCard(reason)


def fields(obj, allowed):
    check(isinstance(obj, dict), f"Expected an object with fields from: {allowed}")
    extra = set(obj) - set(allowed.split())
    if extra:
        raise InvalidCard(f"Unknown field {min(extra)[:48]!r}. Allowed fields: {allowed}")


def label(value, limit, *, empty=False):
    check(isinstance(value, str) and len(value) <= limit and (empty or value.strip())
          and all(c.isprintable() or c == "\n" for c in value),
          f"Expected printable text of length {0 if empty else 1}..{limit}")
    return value


def array(value, minimum, maximum):
    check(isinstance(value, list) and minimum <= len(value) <= maximum,
          f"Expected an array with {minimum}..{maximum} elements")
    return value


def number(value, low=-1e12, high=1e12):
    # Checking both bounds excludes infinities and NaN; bool is not a chart value.
    check(type(value) in (float, int) and low <= value <= high, f"Expected a number in {low}..{high}")
    return value


def tone(obj):
    check(obj.get("tone", "neutral") in ("neutral", "muted", "accent", "positive", "warning", "negative"),
          "tone must be neutral, muted, accent, positive, warning or negative")


def validate_table(block):
    fields(block, "type title columns rows")
    if "title" in block:
        label(block["title"], 120)
    columns = array(block.get("columns"), 1, 4)
    for column in columns:
        label(column, 64)
    for row in array(block.get("rows"), 1, 12):
        for cell in array(row, len(columns), len(columns)):
            if isinstance(cell, str):
                label(cell, 120, empty=True)
            else:
                number(cell)


def validate_chart(block):
    fields(block, "type kind title unit labels series")
    label(block.get("title"), 120)
    check(block.get("kind") in ("bar", "line"), "chart.kind must be bar or line")
    if "unit" in block:
        label(block["unit"], 24)
    labels = array(block.get("labels"), 2 if block["kind"] == "line" else 1, 24)
    for item in labels:
        label(item, 64)
    for series in array(block.get("series"), 1, 3):
        fields(series, "label values tone")
        label(series.get("label"), 64)
        tone(series)
        for value in array(series.get("values"), len(labels), len(labels)):
            number(value)


def validate_diagram(block):
    fields(block, "type title description elements")
    label(block.get("title"), 120)
    label(block.get("description"), 400)
    for shape in array(block.get("elements"), 1, 24):
        check(isinstance(shape, dict), "Each diagram element must be an object")
        tone(shape)
        kind = shape.get("type")
        if kind in ("line", "arrow"):
            fields(shape, "type x1 y1 x2 y2 tone")
            for key, limit in (("x1", 100), ("x2", 100), ("y1", 60), ("y2", 60)):
                number(shape.get(key), 0, limit)
            check((shape["x1"], shape["y1"]) != (shape["x2"], shape["y2"]), "Line endpoints must differ")
        elif kind == "circle":
            fields(shape, "type cx cy r tone")
            x = number(shape.get("cx"), 0, 100)
            y = number(shape.get("cy"), 0, 60)
            check(0 < number(shape.get("r"), 0, min(x, 100 - x, y, 60 - y)), "Circle radius must be positive")
        elif kind == "rect":
            fields(shape, "type x y w h tone")
            x = number(shape.get("x"), 0, 100)
            y = number(shape.get("y"), 0, 60)
            check(0 < number(shape.get("w"), 0, 100 - x), "Rectangle width must be positive")
            check(0 < number(shape.get("h"), 0, 60 - y), "Rectangle height must be positive")
        elif kind == "label":
            fields(shape, "type x y text tone")
            number(shape.get("x"), 0, 100)
            number(shape.get("y"), 0, 60)
            label(shape.get("text"), 40)
        else:
            raise InvalidCard("Diagram elements must be line, arrow, rect, circle or label")


def validate_blocks(blocks, *, grouped=False):
    count = 0
    for block in array(blocks, 1 if grouped else 0, 4 if grouped else 12):
        check(isinstance(block, dict), "Each block must be an object")
        kind = block.get("type")
        count += 1
        if kind == "text":
            fields(block, "type text style tone")
            label(block.get("text"), 600)
            check(block.get("style", "body") in ("heading", "body", "caption"), "Use heading, body or caption")
            tone(block)
        elif kind == "metric":
            fields(block, "type label value detail tone")
            label(block.get("label"), 80)
            label(block.get("value"), 80)
            if "detail" in block:
                label(block["detail"], 180)
            tone(block)
        elif kind == "table":
            validate_table(block)
        elif kind == "chart":
            validate_chart(block)
        elif kind == "diagram":
            validate_diagram(block)
        elif kind == "group":
            fields(block, "type columns blocks")
            check(not grouped and type(block.get("columns")) is int and block["columns"] in (1, 2),
                  "Groups require 1 or 2 columns and cannot be nested")
            count += validate_blocks(block.get("blocks"), grouped=True)
        else:
            raise InvalidCard("Block type must be text, metric, table, chart, diagram or group")
        check(count <= 12, "Use up to 12 blocks including group children")
    return count


def text_lines(blocks):
    for block in blocks:
        kind = block["type"]
        if kind == "text":
            yield block["text"]
        elif kind == "metric":
            yield f"{block['label']}: {block['value']}"
            if "detail" in block:
                yield block["detail"]
        elif kind == "table":
            if "title" in block:
                yield block["title"]
            yield " | ".join(block["columns"])
            for row in block["rows"]:
                yield " | ".join(map(str, row))
        elif kind == "chart":
            unit = f" ({block['unit']})" if "unit" in block else ""
            yield block["title"] + unit
            yield " | ".join(["", *(s["label"] for s in block["series"])])
            for i, caption in enumerate(block["labels"]):
                yield " | ".join([caption, *(str(s["values"][i]) for s in block["series"])])
        elif kind == "diagram":
            yield block["title"]
            yield block["description"]
            labels = [shape["text"] for shape in block["elements"] if shape["type"] == "label"]
            if labels:
                yield " · ".join(labels)
        elif kind == "group":
            yield from text_lines(block["blocks"])
