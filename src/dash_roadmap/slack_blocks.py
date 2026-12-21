"""Validate the Block Kit objects supported by the roadmap digest."""

MAX_BLOCKS = 50
MAX_MESSAGE_CHARS = 40_000
MAX_SECTION_CHARS = 3_000
MAX_CHILDREN = 10
MAX_TITLE_CHARS = 150

MESSAGE_OPTIONS = {"parse": "none", "link_names": False, "unfurl_links": False, "unfurl_media": False}


class InvalidBlocks(ValueError):
    """The native Slack message does not fit the supported Block Kit contract."""


def require(condition):
    if not condition:
        raise InvalidBlocks("Invalid Slack Block Kit payload")


def keys(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= value.keys() <= set(required) | set(optional))


def array(value, maximum):
    require(isinstance(value, list) and 1 <= len(value) <= maximum)
    return value


def string_size(value, maximum):
    require(isinstance(value, str) and bool(value.strip()) and len(value) <= maximum)
    return len(value)


def text_size(obj, maximum, types=("mrkdwn", "plain_text")):
    keys(obj, ("type", "text"), ("verbatim",) if isinstance(obj, dict) and obj.get("type") == "mrkdwn" else ())
    require(obj["type"] in types and type(obj.get("verbatim", True)) is bool)
    return string_size(obj["text"], maximum)


def table_size(block):
    keys(block, ("type", "rows"), ("column_settings",))
    rows = array(block["rows"], 100)
    widths = [len(array(row, 20)) for row in rows]
    require(all(width == widths[0] for width in widths))
    if "column_settings" in block:
        columns = block["column_settings"]
        require(isinstance(columns, list) and len(columns) <= widths[0])
        for column in columns:
            keys(column, (), ("align", "is_wrapped"))
            require(column.get("align", "left") in ("left", "center", "right")
                    and type(column.get("is_wrapped", False)) is bool)
    chars = 0
    for row in rows:
        for cell in row:
            keys(cell, ("type", "text"))
            require(cell["type"] == "raw_text")
            chars += string_size(cell["text"], 10_000)
    require(chars <= 10_000)
    return chars


def block_size(block, *, child=False):
    kind = block.get("type") if isinstance(block, dict) else None
    if kind == "header":
        keys(block, ("type", "text"))
        return 1, text_size(block["text"], MAX_TITLE_CHARS, ("plain_text",))
    if kind == "section":
        keys(block, ("type",), ("text", "fields"))
        require("text" in block or "fields" in block)
        chars = text_size(block["text"], MAX_SECTION_CHARS) if "text" in block else 0
        if "fields" in block:
            chars += sum(text_size(obj, 2000) for obj in array(block["fields"], 10))
        return 1, chars
    if kind == "context":
        keys(block, ("type", "elements"))
        return 1, sum(text_size(obj, 3000) for obj in array(block["elements"], 10))
    if kind == "table" and not child:
        return 1, table_size(block)
    if kind == "container" and not child:
        keys(block, ("type", "title", "is_collapsible", "default_collapsed", "child_blocks"), ("width",))
        require(block["is_collapsible"] is True and block["default_collapsed"] is True
                and block.get("width", "standard") == "standard")
        chars = text_size(block["title"], MAX_TITLE_CHARS, ("plain_text",))
        children = array(block["child_blocks"], MAX_CHILDREN)
        return 1 + len(children), chars + sum(block_size(item, child=True)[1] for item in children)
    raise InvalidBlocks("Unsupported Slack Block Kit block")


def validate_message(payload, *, parent=False):
    """Validate an unbound payload and count its rendered strings and blocks."""
    keys(payload, ("text", "blocks"), MESSAGE_OPTIONS)
    require(all(type(payload.get(key, value)) is type(value) and payload.get(key, value) == value
                for key, value in MESSAGE_OPTIONS.items()))
    chars = string_size(payload["text"], MAX_MESSAGE_CHARS)
    blocks = array(payload["blocks"], MAX_BLOCKS)
    total_blocks = 0
    tables = 0
    for block in blocks:
        block_count, block_chars = block_size(block)
        chars += block_chars
        total_blocks += block_count
        tables += block["type"] == "table"
    require(total_blocks <= MAX_BLOCKS and chars <= MAX_MESSAGE_CHARS and tables <= 1)
    require(not parent or tables == 1)
    return total_blocks, chars
